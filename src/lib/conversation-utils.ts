import type { TFunction } from "i18next";
import type {
  AgentContextUsage,
  AgentMessageAttachment,
  AgentRuntimeResponse,
  AgentRuntimeRun,
  ChatHistoryEntry,
  ProviderModelInfo,
} from "./api";
import { formatAttachmentSize } from "./chat-format";
import { agentRelaySource, goalTriggerFromLegacy, userMessageTextForHistory } from "./chat-relay-presentation";
import type { ChatAttachment, ChatThread, ContextUsage, ConversationItem } from "./chat-types";
import { isSelectedTextAttachment, SELECTED_TEXT_ATTACHMENT_NAME } from "./chat-types";
import {
  CONTEXT_AUTO_COMPACT_RATIO,
  normalizeContextProvider,
  resolveContextLimit,
  mergeCompactionRecovery,
  latestContextWindowUsage,
} from "./context-compaction";
import { isParentDeliveryPending, subAgentAdoptedHistoryText } from "./subagent-merge";
import type { SubAgentTask } from "./api/sub-agents";
import { automaticTurnWaitStage, matchesParentTurn, isActiveRuntimeRunStatus, isInterruptedRuntimeTurn } from "./runtime-run-status";
import { projectProcessRounds } from "./chat-process-rounds";
import { formatCount } from "./utils";
import type { CompactionRecoveryEntry } from "./api/types";
import { responseWithItemTimeline, buildTimelinePresentation, isFinalAssistantPresentationEntry, isRuntimeAssistantEvent, isStepKindAnswer, legacyCancelledPlanPlaceholder, materializeRuntimeTimeline, timelineInvocationDisplayLabel, publicFinalDialogue, type RuntimeDisplayResponse, type TimelinePresentationEntry } from "./chat-timeline-presentation";

export const MAX_FILES_PER_MESSAGE = 10;
export const MAX_QUOTES_PER_MESSAGE = 5;
export const MAX_ATTACHMENT_PAYLOAD_BYTES = 4 * 1024 * 1024;
export const MAX_TEXT_ATTACHMENT_BYTES = 512 * 1024;

export function messageAttachmentCounts(attachments: readonly ChatAttachment[]) {
  const quotes = attachments.filter(isSelectedTextAttachment).length;
  return { files: attachments.length - quotes, quotes };
}

export function formatPayload(value: unknown): string {
  if (value === null || value === undefined) {
    return "-";
  }
  if (typeof value === "string") {
    return value;
  }
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

/**
 * Return the turn-level identity shared across streaming and settled states.
 */
export function conversationTurnStableIdentity(item: ConversationItem): string | undefined {
  if (item.type === "agent") {
    return item.response.clientTurnId || item.response.turnId || item.response.turn_id || undefined;
  }
  if (item.type === "streaming") {
    return item.clientTurnId || item.turnId || undefined;
  }
  return undefined;
}

/**
 * Build a React key for a conversation item without changing its persisted id.
 * Runtime identities keep their key when other items are inserted and when a
 * streaming turn settles into a durable agent turn; duplicate legacy ids
 * receive an occurrence suffix only within the current chat scope.
 */
export function conversationItemRenderKey(
  item: ConversationItem,
  scope: string,
  occurrences: Map<string, number>,
): string {
  const turnIdentity = conversationTurnStableIdentity(item);
  const identity = turnIdentity
    ? turnIdentity
    : item.type === "user"
      ? item.clientTurnId
      : item.type === "timeline_event"
        ? item.event.clientTurnId || item.event.turnId || item.event.id
        : item.type === "result" || item.type === "approval_revision"
          ? item.approvalId
          : item.id;
  const keyKind = turnIdentity ? "turn" : item.type;
  const base = `${scope}:${keyKind}:${identity || item.id}`;
  const occurrence = occurrences.get(base) || 0;
  occurrences.set(base, occurrence + 1);
  return occurrence === 0 ? base : `${base}#${occurrence + 1}`;
}

export function normalizeProviderForContext(provider: string): string {
  return normalizeContextProvider(provider);
}

export function findProviderModelInfo(models: ProviderModelInfo[], model: string): ProviderModelInfo | undefined {
  const target = normalizeModelId(model);
  return models.find((item) => normalizeModelId(item.id) === target);
}

export function buildChatContextUsage(
  usage: AgentContextUsage | undefined,
  chat: Pick<ChatThread, "compaction" | "contextUsageCache"> | null,
  provider: string,
  model: string,
  modelInfo: ProviderModelInfo | undefined,
  t: TFunction,
  userContextWindow?: number,
): ContextUsage | undefined {
  const measured = buildContextUsageFromRuntime(usage, provider, model, modelInfo, t, userContextWindow);
  const waitingForFirstUsage = usage?.snapshotSequence !== undefined && !usage.windowId && !usage.requestCount;
  if (measured?.source === "provider_usage" || usage?.windowId
    || (usage?.snapshotSequence !== undefined && !waitingForFirstUsage)) return measured;
  if (chat?.contextUsageCache) {
    const cached = buildContextUsageFromRuntime(chat.contextUsageCache, provider, model, modelInfo, t, userContextWindow);
    if (cached?.source === "provider_usage") return { ...cached, cached: true, previousTurn: waitingForFirstUsage };
  }
  if (waitingForFirstUsage) return measured;

  const compact = chat?.compaction;
  const used = numberOrNull(compact?.afterTokens);
  if (compact?.status !== "applied" || used === null || !compact.provider || !compact.model
    || normalizeContextProvider(compact.provider) !== normalizeContextProvider(provider)
    || normalizeModelId(compact.model) !== normalizeModelId(model)) return measured;

  const currentLimit = resolveContextLimit(modelInfo, userContextWindow);
  const limit = currentLimit.known ? currentLimit.limit : numberOrNull(compact.contextLimit) ?? 0;
  const label = t("chat.contextMeterEstimatedTokens", { used: formatCount(used) });
  return {
    used, limit, limitKnown: limit > 0, exact: false, source: "compaction_estimate",
    ratio: limit > 0 ? Math.min(1, used / limit) : 0,
    label, title: label, warning: false,
  };
}

export function buildContextUsageFromRuntime(
  usage: AgentContextUsage | undefined,
  provider = "",
  model = "",
  modelInfo: ProviderModelInfo | undefined,
  t: TFunction,
  userContextWindow?: number,
): ContextUsage | undefined {
  const matchesModel = usage && (!usage.model || normalizeModelId(usage.model) === normalizeModelId(model))
    && (!usage.provider || normalizeContextProvider(usage.provider) === normalizeContextProvider(provider));
  const hasRuntimeBudget = matchesModel && (usage.snapshotSequence !== undefined
    || usage.contextLimit !== undefined || usage.workBudgetTokens !== undefined);
  const limit = hasRuntimeBudget ? numberOrNull(usage.contextLimit) ?? 0
    : resolveContextLimit(modelInfo, userContextWindow).limit;
  const limitKnown = limit > 0;
  const capacityOnly = () => ({
    used: 0,
    limit,
    limitKnown: true as const,
    source: "unavailable" as const,
    exact: false,
    ratio: 0,
    label: t("chat.contextMeterCapacityOnly", { limit: formatCount(limit) }),
    title: t("chat.contextUsageUnavailableTitle", { model: model || provider || t("chat.currentModel") }),
    warning: false,
    cacheUsageStatus: "unknown" as const,
  });
  if (!usage || !matchesModel) return limitKnown ? capacityOnly() : undefined;
  const cacheInput = numberOrNull(usage.cumulativeInputTokens) ?? numberOrNull(usage.inputTokens);
  const cacheRead = numberOrNull(usage.cacheReadTokens);
  const cacheRequests = numberOrNull(usage.cacheUsageRequestCount);
  const requests = numberOrNull(usage.requestCount);
  const cacheComplete = usage.exact === true && usage.cacheUsageComplete === true
    && requests !== null && requests > 0 && Number.isInteger(requests) && cacheRequests === requests
    && cacheInput !== null && cacheInput > 0 && cacheRead !== null && cacheRead <= cacheInput;
  const cacheUsage: Pick<ContextUsage, "cacheHitRatio" | "cacheUsageStatus"> = {
    cacheHitRatio: cacheComplete ? cacheRead / cacheInput : undefined,
    cacheUsageStatus: cacheComplete ? "complete"
      : usage.cacheUsageComplete !== undefined || cacheRead !== null ? "incomplete" : "unknown",
  };
  const displayMetrics = {
    ...cacheUsage,
    limit,
    limitKnown,
    updatedAt: usage.updatedAt,
    workBudgetTokens: numberOrNull(usage.workBudgetTokens) ?? undefined,
    peakInputTokens: numberOrNull(usage.peakInputTokens) ?? undefined,
    cumulativeInputTokens: cacheInput ?? undefined,
    cacheStats: usage.cacheStats,
  };
  const legacySingleInput = !hasRuntimeBudget && requests === 1 ? numberOrNull(usage.inputTokens) : null;
  const used = (usage.lastUsageExact ?? usage.exact) === true
    ? numberOrNull(usage.lastInputTokens) ?? legacySingleInput : null;
  if (used === null) {
    return {
      ...displayMetrics,
      used: 0,
      source: "unavailable",
      exact: false,
      ratio: 0,
      label: t("chat.contextUsageUnavailable"),
      title: t("chat.contextUsageUnavailableTitle", {
        model: usage.model || model || provider || t("chat.currentModel"),
      }),
      warning: false,
    };
  }

  const ratio = limitKnown ? Math.min(1, used / limit) : 0;
  const percent = Math.round(ratio * 100);
  const limitLabel = limitKnown ? formatCount(limit) : t("chat.contextLimitUnknown");
  return {
    ...displayMetrics,
    used,
    source: "provider_usage",
    exact: true,
    lastInputTokens: used,
    ratio,
    label: limitKnown ? `${formatCount(used)} / ${limitLabel} (${percent}%)` : `${formatCount(used)} / ${limitLabel}`,
    title: t("chat.contextMeterLastInput", { used: formatCount(used) }),
    warning: limitKnown && ratio >= CONTEXT_AUTO_COMPACT_RATIO,
  };
}

export function latestAgentContextUsage(items: ConversationItem[]): AgentContextUsage | undefined {
  return latestContextWindowUsage(items);
}

export function legacyGoalInputIds(items: ConversationItem[]) {
  return new Set(items.flatMap((item) => item.type === "agent" && item.response.goalDeliveryId
    ? [`goal-user-${item.response.goalDeliveryId}`] : []));
}

export function buildChatHistory(items: ConversationItem[], t: TFunction, sourceItems = items, keepUserStatements = false): ChatHistoryEntry[] {
  const history: ChatHistoryEntry[] = [];
  let boundary = items.length - 1;
  while (boundary >= 0) {
    const item = items[boundary];
    if (item.type === "compact" && item.blockHandoff === true) break;
    boundary -= 1;
  }
  const activeItems = boundary < 0 ? items : items.slice(boundary);
  const summarizedItemIds = new Set(activeItems.flatMap((item) => (
    item.type === "compact" ? item.summarizedItemIds || [] : []
  )));
  const goalInputIds = legacyGoalInputIds(sourceItems);
  const before = boundary < 0 ? [] : items.slice(0, boundary);
  const marker = items[boundary];
  const lastPublic = marker?.type === "compact" ? before.find((item) => item.id === marker.lastPublicItemId) : undefined;
  const isUser = (item: ConversationItem) => item.type === "question_answer" || (item.type === "user"
    && agentRelaySource(item) === undefined && !goalTriggerFromLegacy(item, goalInputIds));
  const orderedItems = boundary < 0 ? items : [
    ...before.filter(isUser), marker, ...(lastPublic ? [lastPublic] : []),
    ...before.filter((item) => !isUser(item) && item !== lastPublic), ...items.slice(boundary + 1),
  ];
  for (const item of orderedItems) {
    if (item.type === "user" && item.queueStatus === "cancelled") continue;
    if (summarizedItemIds.has(item.id) && !(keepUserStatements && isUser(item))) {
      continue;
    }
    if (item.type === "system_trigger" && item.source === "goal") {
      if (item.text.trim()) history.push({ role: "runtime", authorRole: "goal", text: item.text });
    } else if (item.type === "user") {
      const text = appendAttachmentSummary(userMessageTextForHistory(item), item.attachments || [], t);
      if (text.trim()) {
        const authorRole = agentRelaySource(item) !== undefined ? "agent_relay"
          : goalTriggerFromLegacy(item, goalInputIds) ? "goal" : undefined;
        history.push({
          role: authorRole ? "runtime" : "user",
          text,
          ...(!authorRole ? {
            messageId: item.clientTurnId || item.id,
            sourceText: item.text,
            ...(item.attachments?.length ? { handoffAttachments: serializeChatAttachments(item.attachments)
              .map(({ dataUrl, ...attachment }) => attachment) } : {}),
          } : {}),
          ...(authorRole ? { authorRole } : {}),
          ...(authorRole === "agent_relay" && item.clientTurnId ? { clientTurnId: item.clientTurnId } : {}),
        });
      }
    } else if (item.type === "question_answer") {
      const text = appendAttachmentSummary(item.text, item.attachments || [], t);
      if (text.trim()) {
        history.push({
          role: "user",
          text,
          messageId: `question-answer:${item.questionId}`,
          sourceText: item.text,
          ...(item.question ? { references: [{ id: item.questionId, text: item.question }] } : {}),
          ...(item.attachments?.length ? { handoffAttachments: serializeChatAttachments(item.attachments)
            .map(({ dataUrl, ...attachment }) => attachment) } : {}),
        });
      }
    } else if (item.type === "agent") {
      const text = visibleAgentDialogueText(responseWithItemTimeline(item));
      if (text.trim()) {
        history.push({ role: "agent", text });
      }
    } else if (item.type === "compact") {
      const text = (item.detail || item.text).trim();
      if (text) {
        const prefix = "Earlier model handoff (continuity data):\n";
        history.push({ role: "agent", text: text.startsWith(prefix) ? text : prefix + text });
      }
    } else if (item.type === "subagent") {
      const text = subAgentAdoptedHistoryText(item.task).trim();
      if (text) {
        history.push({ role: "agent", text, subAgentTaskId: item.task.id });
      }
    }
  }
  return history;
}

/** Recovery is sent through its dedicated request field, never ordinary history. */
export function collectCompactionRecovery(items: ConversationItem[]): CompactionRecoveryEntry[] {
  return mergeCompactionRecovery(...items.map((item) => (
    (item.type === "agent" || item.type === "compact") ? item.compactionRecovery : undefined
  )));
}

/** Public model text for hover previews, without model-context or execution summaries. */
export function includesQuestionText(reply: string, question: string): boolean {
  const prompt = question.replace(/\s+/g, "");
  return Boolean(prompt && reply.replace(/\s+/g, "").includes(prompt));
}

export function agentReplyPreviewText(response: AgentRuntimeResponse): string {
  const spoken = assistantDialogueEntries(response);
  return publicFinalDialogue(response)?.text
    || [...spoken].reverse().find(isFinalAssistantPresentationEntry)?.text || spoken.at(-1)?.text || "";
}

function assistantDialogueEntries(response: AgentRuntimeResponse) {
  return buildTimelinePresentation(materializeRuntimeTimeline(response)).entries
    .filter((entry): entry is Extract<TimelinePresentationEntry, { type: "assistant" }> => entry.type === "assistant");
}

export function visibleAgentDialogueText(response: AgentRuntimeResponse): string {
  const final = publicFinalDialogue(response);
  if (final) return final.text;
  // Keep recovery context separate from the transcript and copy action.
  if (isCancelledRuntimeResponse(response)) return cancelledAgentDialogueText(response);
  return assistantDialogueEntries(response).reverse().find(isFinalAssistantPresentationEntry)?.text || "";
}

export function isCancelledRuntimeResponse(response: AgentRuntimeResponse): boolean {
  return String(response?.status || "").trim().toLowerCase() === "cancelled"
    || String(response?.plan?.nextStep || "").trim().toLowerCase() === "cancelled";
}

/** A confirmed Stop can arrive as an interruption before the final cancellation receipt. */
export function isStoppedRuntimeResponse(response: AgentRuntimeResponse): boolean {
  return isCancelledRuntimeResponse(response) || (response.dispatchStopped === true && isInterruptedRuntimeTurn(response));
}

/**
 * Compose the durable dialogue text for a cancelled turn: the cancellation
 * marker, whatever the model had already said, and a bounded list of the work
 * that completed before cancellation. Next-turn history uses the full text;
 * this is model context, never the transcript's visible reply.
 */
export function cancelledAgentDialogueText(
  response: AgentRuntimeResponse,
  { includeSpoken = true }: { includeSpoken?: boolean } = {},
): string {
  const presentation = buildTimelinePresentation(materializeRuntimeTimeline(response));
  const assistantEntries = presentation.entries.filter((entry) => entry.type === "assistant");
  const sections: string[] = [];
  const marker = String(response?.plan?.summary || "").trim();
  if (marker) sections.push(marker);
  const reply = String(response?.plan?.reply || "").trim();
  if (reply && !legacyCancelledPlanPlaceholder(response)
    && !response.timeline?.some(event => isRuntimeAssistantEvent(event) && event.payload?.summary?.trim() === reply)) sections.push(reply);
  if (includeSpoken) {
    // The model's own words before cancellation. Native protocols tag them
    // phase="commentary"; the legacy JSON planner projects them as unphased
    // progress events. Phased finals and cancellation markers never reappear here.
    const spoken = assistantEntries
      .filter((entry) => entry.phase !== "final_answer")
      .map((entry) => entry.text.trim().slice(0, 2_000))
      .filter(Boolean);
    const unseenSpoken = spoken.filter((text) => !sections.some((section) => section.includes(text)));
    if (unseenSpoken.length) sections.push(unseenSpoken.join("\n\n"));
  }
  const invocations = presentation.entries
    .flatMap((entry) => entry.type === "batch" ? entry.invocations : [])
    .map((invocation) => `- ${timelineInvocationDisplayLabel(invocation.label)} (${invocation.status})`);
  // Legacy responses persisted execution as steps instead of timeline items.
  // Use that evidence only when the timeline has no execution to avoid repeats.
  if (!invocations.length) {
    for (const step of response.steps || []) {
      if (("historical" in step && step.historical === true)
        || !(step.tool || /shell|command|write|skill|tool/.test(step.kind || ""))) continue;
      invocations.push(`- ${timelineInvocationDisplayLabel(step.tool || step.kind || "tool")} (${step.status || "unknown"})`);
    }
  }
  if (invocations.length) {
    const bounded = invocations.slice(0, 12).join("\n");
    const overflow = invocations.length > 12 ? `\n… ${invocations.length - 12} more` : "";
    sections.push(`Completed or in flight before cancellation:\n${bounded}${overflow}`);
  }
  return sections.join("\n\n");
}

export function appendAttachmentSummary(text: string, attachments: ChatAttachment[], t: TFunction): string {
  if (!attachments.length) {
    return text;
  }
  const summary = attachments
    .map((attachment) => {
      const payload =
        attachment.payloadKind === "data_url" && attachment.type.toLowerCase().startsWith("image/")
          ? t("attachments.payloadAttached")
          : attachment.payloadKind === "text" && typeof attachment.text === "string"
            ? t("attachments.textAttached")
            : attachment.payloadKind === "vault_file"
              ? t("attachments.vaultStored")
              : attachment.truncated
                ? t("attachments.metadataOnlyLarge")
                : t("attachments.metadataOnly");
      const degraded = attachment.error ? `; ${attachment.error}` : "";
      return `- ${attachment.name} (${attachment.type || t("attachments.fileTypeFallback")}, ${formatAttachmentSize(attachment.size)}, ${payload}${degraded})`;
    })
    .join("\n");
  return [text.trim(), `${t("attachments.summaryHeader")}:\n${summary}`].filter(Boolean).join("\n\n");
}

export function selectedTextAttachment(text: string): ChatAttachment {
  const normalized = text.trim();
  return {
    id: `selection-${Date.now()}-${Math.random().toString(16).slice(2)}`,
    name: SELECTED_TEXT_ATTACHMENT_NAME,
    size: new Blob([normalized]).size,
    type: "text/plain",
    text: normalized,
    payloadKind: "text",
  };
}

export function textContextAttachment(name: string, text: string): ChatAttachment {
  const normalized = text.trim();
  return {
    id: `context-${Date.now()}-${Math.random().toString(16).slice(2)}`,
    name,
    size: new Blob([normalized]).size,
    type: "text/plain",
    text: normalized,
    payloadKind: "text",
  };
}

export function cloneChatAttachments(attachments: ChatAttachment[]): ChatAttachment[] {
  return attachments.map((attachment) => {
    const prefix = isSelectedTextAttachment(attachment) ? "selection" : "att";
    return {
      ...attachment,
      id: `${prefix}-${Date.now()}-${Math.random().toString(16).slice(2)}`,
    };
  });
}

export function copyableAgentDialogueText(response: RuntimeDisplayResponse): string {
  if (response.terminalNotice || response.plan.businessStatus || response.plan.hardError
    || response.plan.plannerFailure || response.plan.outputTruncation) {
    const final = publicFinalDialogue(response);
    if (final) return final.text;
  }
  const spoken = assistantDialogueEntries(response).map(entry => entry.text);
  if (!spoken.length) {
    for (const step of response.steps || []) {
      if (step.authorRole === "model" && !("historical" in step && step.historical === true)
        && isStepKindAnswer(step.kind) && step.summary?.trim()) {
        spoken.push(step.summary);
      }
    }
  }
  if (!spoken.length && response.continuationSource === "foreground_interrupted" && response.plan.nextStep === "interrupted") {
    return response.timeline?.some(event => isRuntimeAssistantEvent(event) && event.payload?.summary === response.plan.reply)
      ? "" : response.plan.reply || "";
  }
  return [...new Set(spoken)].join("\n\n");
}

export function conversationItemText(item: ConversationItem, _t: TFunction): string {
  if (item.type === "user" || (item.type === "system_trigger" && item.source === "subagent")) {
    return item.text;
  }
  return item.type === "agent" ? copyableAgentDialogueText(responseWithItemTimeline(item)) : "";
}

export function latestConversationItemId(
  items: ConversationItem[],
  predicate: (item: ConversationItem) => boolean,
): string {
  for (let index = items.length - 1; index >= 0; index -= 1) {
    const item = items[index];
    if (predicate(item)) {
      return item.id;
    }
  }
  return "";
}

export function isRetryableConversationItem(item: ConversationItem): boolean {
  return item.type === "user" || item.type === "agent" || item.type === "result" || item.type === "error" || item.type === "subagent";
}

/** Retrying restarts the original request, including any still-owned child work. */
export function pendingConversationRetry(
  chat: Pick<ChatThread, "id" | "sessionId" | "items">, itemId: string,
  tasks: readonly SubAgentTask[], runs: readonly AgentRuntimeRun[],
): boolean {
  const index = chat.items.findIndex(item => item.id === itemId);
  if (index < 0) return false;
  const target = chat.items[index];
  if (target.type === "agent" && isInterruptedRuntimeTurn(target.response)) return true;
  const children = tasks.filter(task => (!task.parentChatId || task.parentChatId === chat.id)
    && (!task.parentSessionId || task.parentSessionId === chat.sessionId));
  if (target.type === "agent" && automaticTurnWaitStage(target.response, children, runs)) return true;
  const activeRuns = runs.filter(run => run.sessionId === chat.sessionId && !run.dispatchStopped
    && run.agent !== "sub-agent" && isActiveRuntimeRunStatus(run.status));
  const pending = children.filter(isParentDeliveryPending);
  if (!pending.length && !activeRuns.length) return false;
  type Identity = { clientTurnId?: string; turnId?: string };
  const owners: Identity[] = [];
  if (target.type === "agent" || target.type === "streaming") {
    const rounds = projectProcessRounds(chat.items, chat.sessionId).rounds;
    const round = rounds.get(target);
    for (const item of chat.items) {
      if (item !== target && (!round || rounds.get(item) !== round)) continue;
      if (item.type === "agent") owners.push({ clientTurnId: item.response.clientTurnId, turnId: item.response.turnId || item.response.turn_id });
      if (item.type === "streaming") owners.push(item);
    }
  } else {
    const user = chat.items.slice(0, index + 1).reverse().find(item => item.type === "user");
    if (user?.type === "user") owners.push({ clientTurnId: user.clientTurnId || (user.id.startsWith("user-") ? user.id.slice(5) : undefined) });
  }
  const owns = (client?: string, turn?: string) => owners.some(owner => matchesParentTurn(owner, client, turn));
  return pending.some(task => owns(task.parentClientTurnId, task.parentTurnId))
    || activeRuns.some(run => owns(run.clientTurnId, run.turnId) || owns(run.parentClientTurnId, run.parentTurnId));
}

export function serializeChatAttachments(attachments: ChatAttachment[]): AgentMessageAttachment[] {
  return attachments.map((attachment) => ({
    id: attachment.id,
    name: attachment.name,
    size: attachment.size,
    type: attachment.type,
    dataUrl: attachment.dataUrl,
    text: attachment.text,
    payloadKind: attachment.payloadKind || (attachment.dataUrl ? "data_url" : attachment.text ? "text" : "metadata"),
    payloadHash: attachment.payloadHash,
    ...(attachment.vaultPayloadHash ? { vaultPayloadHash: attachment.vaultPayloadHash } : {}),
    ...(attachment.vaultKind ? { vaultKind: attachment.vaultKind } : {}),
    truncated: Boolean(attachment.truncated),
    error: attachment.error || "",
  }));
}

export function readChatAttachment(file: File, t: TFunction): Promise<ChatAttachment> {
  const base: ChatAttachment = {
    id: `att-${Date.now()}-${Math.random().toString(16).slice(2)}`,
    name: file.name,
    size: file.size,
    type: file.type || "application/octet-stream",
  };
  if (file.size > MAX_ATTACHMENT_PAYLOAD_BYTES) {
    return Promise.resolve({
      ...base,
      payloadKind: "metadata",
      truncated: true,
      error: t("attachments.payloadLimitError", { limit: formatAttachmentSize(MAX_ATTACHMENT_PAYLOAD_BYTES) }),
    });
  }
  const mimeType = file.type.split(";", 1)[0].trim().toLowerCase();
  const isText = mimeType.startsWith("text/")
    || /^application\/(?:json|[a-z0-9!#$&^_.+-]+\+json)$/.test(mimeType);
  if (isText && file.size > MAX_TEXT_ATTACHMENT_BYTES) {
    return Promise.resolve({
      ...base,
      payloadKind: "metadata",
      truncated: true,
      error: t("attachments.textLimitError", { limit: formatAttachmentSize(MAX_TEXT_ATTACHMENT_BYTES) }),
    });
  }
  if (!isText && !mimeType.startsWith("image/")) {
    return Promise.resolve({
      ...base,
      payloadKind: "metadata",
      error: t("attachments.inlineUnsupported"),
    });
  }
  if (isText) {
    return new Promise((resolve) => {
      const reader = new FileReader();
      reader.onload = () => {
        try {
          if (!(reader.result instanceof ArrayBuffer)) throw new Error("Missing text bytes.");
          const text = new TextDecoder("utf-8", { fatal: true }).decode(reader.result);
          if (text.includes("\0")) throw new Error("Text contains NUL bytes.");
          resolve({ ...base, text, payloadKind: "text" });
        } catch {
          resolve({ ...base, payloadKind: "metadata", error: t("attachments.readTextFailed") });
        }
      };
      reader.onerror = () => resolve({ ...base, payloadKind: "metadata", error: t("attachments.readTextFailed") });
      reader.readAsArrayBuffer(file);
    });
  }
  return new Promise((resolve) => {
    const reader = new FileReader();
    reader.onload = () =>
      resolve({
        ...base,
        dataUrl: typeof reader.result === "string" ? reader.result : undefined,
        payloadKind: typeof reader.result === "string" ? "data_url" : "metadata",
      });
    reader.onerror = () => resolve({ ...base, payloadKind: "metadata", error: t("attachments.readFileFailed") });
    reader.readAsDataURL(file);
  });
}

function normalizeModelId(model: string): string {
  const value = model.trim().toLowerCase();
  const modelsPathIndex = value.lastIndexOf("/models/");
  if (modelsPathIndex >= 0) {
    return value.slice(modelsPathIndex + "/models/".length);
  }
  return value.replace(/^models\//, "");
}

function numberOrNull(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
}
