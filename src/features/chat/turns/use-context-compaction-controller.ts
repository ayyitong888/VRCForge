import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { compactAgentHistory, type AgentContextUsage, type ChatHistoryEntry, type CompactAgentHistoryResponse } from "../../../lib/api";
import type { ChatCompactionState, ChatThread, ConversationItem } from "../../../lib/chat-types";
import {
  contextPressureRatio,
  boundedCompactionAttempts,
  boundedCompactionLatencyMs,
  boundedCompactionSummaryCharacters,
  mergeCompactionProviderUsage,
} from "../../../lib/chat-compaction-state";
import { stripTransientConversationItems } from "../../../lib/chat-thread";
import { compactionProviderDetail, providerNoticeText } from "../../../lib/chat-timeline-presentation";
import {
  estimateIncomingContextTokens,
  estimateTextTokens,
  contextUsageMatchesModel,
  buildDurableCompactionStateEntries,
  evaluateCompactionBudget,
  fingerprintCompactionSource,
  mergeCompactionRecovery,
  projectRuntimeCompactionItems,
  resolveContextLimit,
  CONTEXT_COMPACTION_HARD_LIMIT_RATIO,
  CONTEXT_AUTO_COMPACT_RATIO,
  type ContextCompactionBudgetDecision,
} from "../../../lib/context-compaction";
import { buildChatHistory, latestAgentContextUsage, visibleAgentDialogueText } from "../../../lib/conversation-utils";
import type { PrepareTurnContextInput, PreparedTurnContext } from "./turn-types";

type CompactTrigger = "manual" | "auto";
type CompactPhase = "standalone" | "pre_turn" | "mid_turn";

type CompactRequest = {
  chatId: string;
  endpoint: string;
  trigger: CompactTrigger;
  phase: CompactPhase;
  provider?: string;
  model?: string;
  contextLimit?: number;
  incomingText?: string;
  incomingAttachments?: PrepareTurnContextInput["turn"]["attachments"];
  signal?: AbortSignal;
};

type CompactOutcome = {
  status: "skipped" | "applied" | "failed" | "cancelled";
  decision?: ContextCompactionBudgetDecision;
  chat?: ChatThread;
};

type UseContextCompactionControllerParams = {
  readContextChat: (chatId: string, signal?: AbortSignal) => Promise<ChatThread | undefined>;
  getChatById: (chatId: string) => ChatThread | undefined;
  updateChat: (chatId: string, updater: (chat: ChatThread) => ChatThread) => boolean;
  updateChatIfRevision: (
    chatId: string,
    expectedRevision: number | undefined,
    updater: (chat: ChatThread) => ChatThread,
  ) => boolean;
  persistChatsNow: (chatId?: string) => Promise<void>;
  setError: (message: string) => void;
  hasUnresolvedRuntimeState?: (chatId: string, sessionId: string, allowPendingApproval?: boolean) => boolean;
};

export function useContextCompactionController({
  readContextChat,
  getChatById,
  updateChat,
  updateChatIfRevision,
  persistChatsNow,
  setError,
  hasUnresolvedRuntimeState,
}: UseContextCompactionControllerParams) {
  const { t, i18n } = useTranslation();
  const jobsRef = useRef(new Map<string, AbortController>());
  const hasUnresolvedRuntimeStateRef = useRef(hasUnresolvedRuntimeState);
  hasUnresolvedRuntimeStateRef.current = hasUnresolvedRuntimeState;
  const [activeJobCount, setActiveJobCount] = useState(0);

  function syncActiveJobCount() {
    setActiveJobCount(jobsRef.current.size);
  }

  function cancelCompaction(chatId: string) {
    jobsRef.current.get(chatId)?.abort();
  }

  async function runCompaction(request: CompactRequest, prepared?: ChatThread): Promise<CompactOutcome> {
    const jobs = jobsRef.current;
    if (jobs.has(request.chatId)) return { status: "skipped" };
    const controller = new AbortController();
    const unlinkAbort = forwardAbort(request.signal, controller);
    jobs.set(request.chatId, controller);
    syncActiveJobCount();
    try {
      const snapshot = prepared ?? await readContextChat(request.chatId, controller.signal);
      if (controller.signal.aborted) return { status: "cancelled" };
      if (!snapshot) return { status: "skipped" };
      return await compactSnapshot(request, snapshot, controller);
    } catch (cause) {
      if (controller.signal.aborted) return { status: "cancelled" };
      throw cause;
    } finally {
      unlinkAbort();
      jobs.delete(request.chatId);
      syncActiveJobCount();
    }
  }

  async function compactSnapshot(
    request: CompactRequest, snapshot: ChatThread, controller: AbortController,
  ): Promise<CompactOutcome> {
    const allowPendingApproval = request.trigger === "manual";
    if (hasUnresolvedRuntimeStateRef.current?.(request.chatId, snapshot.sessionId, allowPendingApproval)) {
      return { status: "skipped" };
    }
    const requireNative = Boolean(allowPendingApproval && hasUnresolvedRuntimeStateRef.current?.(request.chatId, snapshot.sessionId));
    const mayCompactNative = Boolean(snapshot.sessionId && request.provider && request.model);
    const snapshotItems = stripTransientConversationItems(snapshot.items);
    const history = [
      ...buildChatHistory(snapshotItems, t),
      ...buildDurableCompactionStateEntries(snapshotItems),
    ];
    if (!history.length && !mayCompactNative) {
      if (request.trigger === "manual") {
        setError(t("compact.noContent"));
      }
      return { status: "skipped" };
    }

    const snapshotRevision = normalizeRevision(snapshot.revision);
    const projectedDigest = fingerprintCompactionSource([
      ...history,
      ...(request.incomingText || request.incomingAttachments?.length
        ? [{
            role: "user" as const,
            text: request.incomingText || "",
            attachments: (request.incomingAttachments || []).map((attachment) => ({
              name: attachment.name,
              type: attachment.type,
              size: attachment.size,
              payloadKind: attachment.payloadKind,
            })),
          }]
        : []),
    ]);
    const contextLimit = request.contextLimit && request.contextLimit > 0
      ? { limit: request.contextLimit, known: true, source: "provider" as const }
      : resolveContextLimit();
    const measuredUsage = latestAgentContextUsage(snapshotItems)
      || (snapshotItems.some((item) => item.type === "compact") ? undefined : snapshot.contextUsageCache);
    const usage = contextUsageMatchesModel(measuredUsage, request.provider || "", request.model || "")
      ? measuredUsage
      : undefined;
    let decision = evaluateCompactionBudget({
      usage,
      contextLimit,
      incomingText: request.incomingText,
      incomingAttachments: request.incomingAttachments,
      sourceDigest: projectedDigest,
      previousCompaction: snapshot.compaction,
    });

    if (request.trigger === "manual") {
      const projectedTokens = estimateHistoryTokens(history)
        + estimateIncomingContextTokens(request.incomingText, request.incomingAttachments);
      decision = { ...decision, projectedTokens };
    }

    if (request.trigger === "auto" && !decision.shouldCompact) {
      if (decision.level === "prefire" && decision.reason === "prefire") {
        if (snapshot.compaction?.status !== "prefire" || snapshot.compaction.sourceDigest !== projectedDigest) {
          updateChatIfRevision(request.chatId, snapshotRevision, (chat) => ({
            ...chat,
            compaction: {
              generation: `prefire-${Date.now()}-${Math.random().toString(16).slice(2)}`,
              status: "prefire",
              trigger: "auto",
              phase: request.phase,
              sourceDigest: projectedDigest,
              beforeTokens: decision.projectedTokens,
              contextLimit: contextLimit.limit,
              minimumReductionTokens: decision.minimumReductionTokens,
              provider: request.provider,
              model: request.model,
              startedAt: new Date().toISOString(),
              attempts: 0,
            },
          }));
        }
      } else if (snapshot.compaction?.status === "prefire") {
        const completedAt = new Date().toISOString();
        updateChatIfRevision(request.chatId, snapshotRevision, (chat) => ({
          ...chat,
          compaction: {
            ...chat.compaction!,
            status: "idle",
            prefireOutcome: "waste",
            completedAt,
            latencyMs: boundedCompactionLatencyMs(chat.compaction?.startedAt, completedAt),
            failureClass: "prefire_cleared",
          },
        }));
      }
      return { status: "skipped", decision, chat: snapshot };
    }

    let generation = `compact-${Date.now()}-${Math.random().toString(16).slice(2)}`;
    while (snapshotItems.some((item) => item.id === generation)) generation += "-";
    // Use the same replacement projection to identify the items being summarized.
    const retainedProjection = buildReplacementItems(snapshotItems, {
      id: generation, type: "compact", text: "", detail: "", status: "completed",
    });
    const sourceMarker = retainedProjection.find((item) => item.type === "compact" && item.id === generation);
    const summarizedIds = new Set(sourceMarker?.type === "compact" ? sourceMarker.summarizedItemIds || [] : []);
    const summarySourceItems = snapshotItems.filter((item) => summarizedIds.has(item.id)
      || item.type === "user" || item.type === "question_answer");
    const summaryHistory = summarizedIds.size ? [
      ...buildChatHistory(summarySourceItems, t, snapshotItems, true),
      ...buildDurableCompactionStateEntries(summarySourceItems),
    ] : [];
    if (!summaryHistory.length && !mayCompactNative) {
      if (request.trigger === "manual") setError(t("compact.noContent"));
      return { status: "skipped", decision, chat: snapshot };
    }
    const priorCompactionUsage = previousCompactionUsage(snapshot.compaction);
    const beforeTokens = decision.projectedTokens ?? estimateHistoryTokens(history);
    const prefireHit = request.trigger === "auto"
      && snapshot.compaction?.status === "prefire"
      && snapshot.compaction.provider === request.provider
      && snapshot.compaction.model === request.model
      && snapshot.compaction.contextLimit === (contextLimit.known ? contextLimit.limit : undefined);
    const priorPressure = contextLimit.known && snapshot.compaction?.contextLimit === contextLimit.limit
      && contextPressureRatio(snapshot.compaction) !== undefined ? snapshot.compaction : undefined;
    const startState: ChatCompactionState = {
      generation,
      status: "compacting",
      trigger: request.trigger,
      phase: request.phase,
      sourceDigest: projectedDigest,
      beforeTokens,
      ...(priorPressure ? { pressure: true, afterTokens: priorPressure.afterTokens } : {}),
      contextLimit: contextLimit.known ? contextLimit.limit : undefined,
      minimumReductionTokens: decision.minimumReductionTokens,
      provider: request.provider,
      model: request.model,
      prefireOutcome: prefireHit ? "hit" : undefined,
      startedAt: new Date().toISOString(),
      attempts: 1,
      providerUsage: priorCompactionUsage,
    };
    if (!updateChatIfRevision(request.chatId, snapshotRevision, (chat) => ({ ...chat, compaction: startState }))) {
      return { status: "skipped", decision };
    }
    const workingRevision = snapshotRevision + 1;
    let failureClassOverride: string | undefined;
    let providerError: ChatCompactionState["providerError"];
    let compactionProviderUsage = priorCompactionUsage;
    let compactionResponseReceived = false;

    try {
      const payload: CompactAgentHistoryResponse = await compactAgentHistory(request.endpoint, {
        history: summaryHistory,
        signal: controller.signal,
        trigger: request.trigger,
        phase: request.phase,
        sourceDigest: fingerprintCompactionSource(summaryHistory),
        language: i18n.resolvedLanguage || i18n.language,
        provider: request.provider,
        model: request.model,
        sessionId: snapshot.sessionId,
        projectRoot: snapshot.projectPath,
        requireNative,
        realContextLimit: contextLimit.known ? contextLimit.limit : undefined,
      });
      compactionResponseReceived = true;
      if (payload.status === "below_threshold") {
        updateChat(request.chatId, (chat) => chat.compaction?.generation === generation
          ? { ...chat, compaction: snapshot.compaction } : chat);
        return { status: "skipped", chat: getChatById(request.chatId) };
      }
      compactionProviderUsage = mergeCompactionProviderUsage(compactionProviderUsage, payload.providerUsage);
      if (payload.status === "no_content") {
        markLatestGeneration(request.chatId, generation, "idle", "no_content", t("compact.noContent"));
        if (request.trigger === "manual") setError(t("compact.noContent"));
        return { status: "skipped", decision, chat: getChatById(request.chatId) };
      }
      const compactedContextLimit = payload.contextLimit ?? startState.contextLimit;
      if (payload.pressure && !payload.ok && payload.afterTokens !== undefined && compactedContextLimit !== undefined) {
        updateChatIfRevision(request.chatId, workingRevision, (chat) => ({
          ...chat,
          compaction: { ...startState, status: "suppressed", pressure: true, attempts: 0,
            contextLimit: compactedContextLimit, afterTokens: payload.afterTokens, providerUsage: compactionProviderUsage },
        }));
        return { status: "skipped", decision: {
          ...decision,
          level: payload.afterTokens + decision.incomingTokens >= Math.ceil(compactedContextLimit * CONTEXT_COMPACTION_HARD_LIMIT_RATIO)
            ? "hard-limit" : "compact",
        }, chat: getChatById(request.chatId) };
      }

      const summary = String(payload.summary || "").trim();
      if (!summary) {
        failureClassOverride = payload.failureClass || payload.fallbackReason || "empty_summary";
        if (payload.providerError) providerError = compactionProviderDetail(payload.providerError);
        throw new Error("Compaction returned an empty summary.");
      }
      const replacementItems = buildReplacementItems(snapshotItems, {
        id: generation,
        type: "compact",
        text: t("compact.completed"),
        detail: summary,
        status: "completed",
        entryCount: payload.entryCount ?? history.length,
        beforeTokens: payload.beforeTokens ?? beforeTokens,
        contextLimit: compactedContextLimit,
        compactionRecovery: mergeCompactionRecovery(
          ...snapshotItems.map((item) => (item.type === "agent" || item.type === "compact") ? item.compactionRecovery : undefined),
          payload.recovery,
        ),
        createdAt: new Date().toISOString(),
      });
      const compactedHistoryTokens = payload.afterTokens ?? estimateHistoryTokens(buildChatHistory(replacementItems, t));
      const afterTokens = payload.afterTokens ?? (compactedHistoryTokens
        + estimateIncomingContextTokens(request.incomingText, request.incomingAttachments));
      const pressure = payload.pressure ?? (compactedContextLimit !== undefined && compactedContextLimit > 0
        && compactedHistoryTokens >= Math.ceil(compactedContextLimit * CONTEXT_AUTO_COMPACT_RATIO));
      const latestBeforeCommit = getChatById(request.chatId);
      if (!payload.nativeApplied && latestBeforeCommit && hasUnresolvedRuntimeStateRef.current?.(request.chatId, latestBeforeCommit.sessionId, allowPendingApproval)) {
        markLatestGeneration(request.chatId, generation, "failed", "runtime_pending", t("compact.failed"), undefined, compactionProviderUsage);
        return { status: "skipped", decision, chat: latestBeforeCommit };
      }
      const appliedItems = replacementItems.map((item) => (
        item.type === "compact" && item.id === generation ? { ...item, afterTokens } : item
      ));

      if (!payload.nativeApplied && controller.signal.aborted) {
        markLatestGeneration(request.chatId, generation, "cancelled", "cancelled", t("compact.cancelled"), undefined, compactionProviderUsage);
        return { status: "cancelled", decision, chat: getChatById(request.chatId) };
      }

      const appliedAt = new Date().toISOString();
      const appliedState: ChatCompactionState = {
        ...startState,
        status: "applied",
        summaryDigest: payload.summaryDigest,
        beforeTokens: payload.beforeTokens ?? beforeTokens,
        afterTokens: compactedHistoryTokens,
        pressure,
        contextLimit: compactedContextLimit,
        entryCount: payload.entryCount ?? history.length,
        retainedEntryCount: payload.retainedEntryCount,
        fidelity: payload.fidelity || "full",
        attempts: boundedCompactionAttempts(payload.attempts ?? payload.providerAttempts ?? 1),
        latencyMs: boundedCompactionLatencyMs(startState.startedAt, appliedAt),
        retainedSummaryCharacters: boundedCompactionSummaryCharacters(summary.length),
        completedAt: appliedAt,
        failureClass: payload.failureClass || payload.fallbackReason,
        providerUsage: compactionProviderUsage,
      };
      const committed = updateChatIfRevision(request.chatId, workingRevision, (chat) => ({
        ...chat,
        sessionId: payload.nativeApplied ? chat.sessionId : "",
        // The compaction projection preserves source rows and appends its
        // marker. Keep unloaded source rows on disk.
        items: [...stripTransientConversationItems(chat.items), ...appliedItems.filter(item => item.id === generation)],
        compaction: appliedState,
      }));
      if (!committed) {
        markLatestGeneration(request.chatId, generation, "failed", "stale_snapshot", t("compact.failed"), undefined, compactionProviderUsage);
        return { status: "failed", decision, chat: getChatById(request.chatId) };
      }

      const committedRevision = workingRevision + 1;
      try {
        await persistChatsNow(request.chatId);
      } catch (cause) {
        failureClassOverride = "persistence";
        const restored = updateChatIfRevision(request.chatId, committedRevision, (chat) => ({
          ...chat,
          sessionId: snapshot.sessionId,
          items: chat.items.filter(item => item.id !== generation),
          contextUsageCache: snapshot.contextUsageCache,
          compaction: {
            ...startState,
            providerUsage: compactionProviderUsage,
            status: "failed",
            completedAt: new Date().toISOString(),
            failureClass: "persistence",
            message: t("compact.failed"),
          },
        }));
        if (restored) {
          await persistChatsNow(request.chatId).catch(() => undefined);
        }
        throw cause;
      }
      return { status: "applied", decision, chat: getChatById(request.chatId) };
    } catch (cause) {
      if (!compactionResponseReceived) {
        compactionProviderUsage = mergeCompactionProviderUsage(compactionProviderUsage, {
          exact: false,
          unavailableReason: "provider_usage_missing",
        });
      }
      const cancelled = controller.signal.aborted || failureClassOverride === "cancelled";
      const failureClass = cancelled ? "cancelled" : failureClassOverride || classifyCompactionFailure(cause);
      markLatestGeneration(
        request.chatId,
        generation,
        cancelled ? "cancelled" : request.trigger === "auto" && isStickyFailure(failureClass) ? "suppressed" : "failed",
        failureClass,
        cancelled ? t("compact.cancelled") : t("compact.failed"),
        undefined,
        compactionProviderUsage,
        cancelled ? undefined : providerError,
      );
      return { status: cancelled ? "cancelled" : "failed", decision, chat: getChatById(request.chatId) };
    }
  }

  async function prepareTurnContext(input: PrepareTurnContextInput): Promise<PreparedTurnContext | null> {
    const chat = await readContextChat(input.chatId, input.signal);
    if (!chat) {
      return null;
    }
    if (input.pinnedSessionId) return { baseItems: chat.items, sessionId: chat.sessionId,
      attachmentPayloads: chat.attachmentPayloads, compactedAttachmentRefs: chat.compactedAttachmentRefs };
    const outcome = await runCompaction({
      chatId: input.chatId,
      endpoint: input.endpoint,
      trigger: "auto",
      phase: "pre_turn",
      provider: input.turn.provider,
      model: input.turn.model,
      contextLimit: input.turn.contextLimit,
      incomingText: input.turn.text,
      incomingAttachments: input.turn.attachments,
      signal: input.signal,
    }, chat);
    if (outcome.status === "cancelled") {
      throw new Error(t("compact.cancelled"));
    }
    const live = getChatById(input.chatId);
    if (!live) return null;
    const latest = live.revision !== chat.revision
      ? await readContextChat(input.chatId, input.signal) : chat;
    if (!latest) return null;
    if (outcome.status === "applied" && !latest.sessionId && latest.compaction?.afterTokens !== undefined
      && latest.compaction.contextLimit !== undefined
      && latest.compaction.afterTokens + (outcome.decision?.incomingTokens ?? 0)
        >= Math.ceil(latest.compaction.contextLimit * CONTEXT_COMPACTION_HARD_LIMIT_RATIO)) {
      throw new Error(t("compact.contextSendLimit"));
    }
    if (outcome.status === "failed" && outcome.decision?.level === "hard-limit") {
      const detail = outcome.chat?.compaction?.providerError;
      throw new Error((detail && providerNoticeText(detail, t)) || t("compact.failed"));
    }
    if (outcome.status === "skipped" && outcome.decision?.level === "hard-limit") {
      throw new Error(t("compact.failed"));
    }
    return {
      baseItems: latest.items,
      attachmentPayloads: latest.attachmentPayloads,
      compactedAttachmentRefs: latest.compactedAttachmentRefs,
      sessionId: latest.sessionId,
      compactionGeneration: latest.compaction?.generation,
    };
  }

  function markLatestGeneration(
    chatId: string,
    generation: string,
    status: ChatCompactionState["status"],
    failureClass: string,
    message: string,
    afterTokens?: number,
    providerUsage?: AgentContextUsage,
    providerError?: ChatCompactionState["providerError"],
  ) {
    updateChat(chatId, (chat) => {
      if (chat.compaction?.generation !== generation) {
        return chat;
      }
      const completedAt = new Date().toISOString();
      return {
        ...chat,
        compaction: {
          ...chat.compaction,
          status,
          completedAt,
          latencyMs: boundedCompactionLatencyMs(chat.compaction.startedAt, completedAt),
          afterTokens: afterTokens ?? chat.compaction.afterTokens,
          providerUsage: providerUsage ?? chat.compaction.providerUsage,
          failureClass,
          suppressionReason: status === "suppressed" ? failureClass : undefined,
          message,
          providerError,
        },
      };
    });
  }

  return {
    anyCompacting: activeJobCount > 0,
    isCompacting: (chatId: string) => jobsRef.current.has(chatId),
    compactChat: (request: Pick<CompactRequest, "chatId" | "endpoint" | "provider" | "model" | "contextLimit" | "signal">) =>
      runCompaction({ ...request, trigger: "manual", phase: "standalone" }),
    prepareTurnContext,
    cancelCompaction,
  };
}

function previousCompactionUsage(state: ChatCompactionState | undefined): AgentContextUsage | undefined {
  if (!state) return undefined;
  if (state.providerUsage) return state.providerUsage;
  // A legacy applied/failed generation may have consumed a provider request
  // before 075 added this field. Preserve that uncertainty instead of treating
  // the absent receipt as a zero-cost operation.
  if (["compacting", "applied", "failed", "suppressed", "cancelled"].includes(state.status)) {
    return { exact: false, unavailableReason: "provider_usage_missing" };
  }
  return undefined;
}

function buildReplacementItems(
  items: ConversationItem[],
  compactItem: Extract<ConversationItem, { type: "compact" }>,
): ConversationItem[] {
  const durable = stripTransientConversationItems(items);
  return projectRuntimeCompactionItems(durable, new Set(durable.map((item) => item.id)), compactItem,
    (response) => Boolean(visibleAgentDialogueText(response))).items;
}

function estimateHistoryTokens(history: ChatHistoryEntry[]): number {
  return history.reduce((total, entry) => total + estimateTextTokens(entry.text) + 8, 0);
}

function forwardAbort(source: AbortSignal | undefined, target: AbortController): () => void {
  if (!source) {
    return () => undefined;
  }
  const abort = () => target.abort(source.reason);
  if (source.aborted) {
    abort();
    return () => undefined;
  }
  source.addEventListener("abort", abort, { once: true });
  return () => source.removeEventListener("abort", abort);
}

function normalizeRevision(value: unknown): number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : 0;
}

function classifyCompactionFailure(cause: unknown): string {
  const message = (cause instanceof Error ? cause.message : String(cause)).toLowerCase();
  if (/401|403|unauthor|forbidden|api.?key|auth|credit|quota|billing/.test(message)) {
    return "auth_credit";
  }
  if (/schema|json|empty|malformed|privacy|secret|redact/.test(message)) {
    return "schema_privacy";
  }
  if (/context|too large|too long|size|token limit/.test(message)) {
    return "size";
  }
  if (/timeout|timed out|offline|unreachable|network|temporar|429|5\d\d/.test(message)) {
    return "transient";
  }
  return "unknown";
}

function isStickyFailure(failureClass: string): boolean {
  return failureClass === "auth_credit" || failureClass === "schema_privacy" || failureClass === "size";
}
