import type { ChatTimelineEvent, ChatTimelineEventKind, ConversationItem } from "./chat-types";
import type { AgentContextUsage, RuntimeOutputTruncation, RuntimePauseStatus, RuntimeToolPagination, RuntimeTurnLineage } from "./api/types";
import { runtimeTurnLineage } from "./runtime-turn-lineage";

export type AgentRuntimeDeltaEvent = RuntimeTurnLineage & {
  type: "agentRuntimeDelta";
  sessionId?: string;
  turnId?: string;
  clientTurnId?: string;
  startedAt?: string;
  textDelta?: string;
  reasoningDelta?: { itemId: string; regime: "raw" | "summary" | "opaque"; delta?: string; done?: boolean };
  authorRole?: ChatTimelineEvent["payload"]["authorRole"];
  phase?: string;
  timelineEvent?: unknown;
  activity?: boolean;
  turnSeq?: number;
  runningTool?: string;
  providerRequestIndex?: number;
  providerRequestStarted?: boolean;
  done?: boolean;
  providerRetry?: AgentProviderRetryState;
  contextUsage?: AgentContextUsage;
  consumedSteerInputIds?: string[];
};

export type AgentProviderRetryState = {
  attempt: number;
  max: number;
  reason?: "connection" | "timeout" | "rate_limit" | "capacity" | "empty_response";
  statusCode?: number;
  terminal?: "NO_MORE_RETRY";
};

export type AgentRuntimePhase =
  | "preparing"
  | "compacting_context"
  | "waiting_for_model"
  | "receiving_response"
  | "running_tool"
  | "waiting_for_approval"
  | "verifying";

const AGENT_RUNTIME_PHASES = new Set<AgentRuntimePhase>([
  "preparing",
  "compacting_context",
  "waiting_for_model",
  "receiving_response",
  "running_tool",
  "waiting_for_approval",
  "verifying",
]);

export function normalizeAgentRuntimePhase(value: unknown): AgentRuntimePhase | undefined {
  const normalized = typeof value === "string" ? value.trim().toLowerCase() : "";
  return AGENT_RUNTIME_PHASES.has(normalized as AgentRuntimePhase)
    ? normalized as AgentRuntimePhase
    : undefined;
}

const AGENT_RUNTIME_TIMELINE_KINDS = new Set<ChatTimelineEventKind>([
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

const SUBAGENT_STATUSES = new Set(["created", "started", "completed", "failed"] as const);

function boundedTimelineText(value: unknown, limit: number): string | undefined {
  if (typeof value !== "string") return undefined;
  const bounded = value.trim().slice(0, limit);
  return bounded || undefined;
}

export function timelineWebSearchFields(payload: Record<string, unknown>): Pick<ChatTimelineEvent["payload"], "webSearch" | "webSearchTrusted"> {
  const trusted = payload.webSearchTrusted === "provider_receipt_v1";
  const legacy = payload.tool === "vrcforge_web_search" && payload.webSearchTrusted === undefined && !payload.callEventId;
  const value = payload.webSearch;
  if ((!trusted && !legacy) || !value || typeof value !== "object" || Array.isArray(value)) return {};
  const source = value as Record<string, unknown>;
  if (typeof source.provider !== "string" || !source.provider || !Array.isArray(source.sources)) return {};
  const sources = source.sources.slice(0, 20).flatMap(item => {
    if (!item || typeof item !== "object" || Array.isArray(item)) return [];
    const record = item as Record<string, unknown>;
    if (typeof record.title !== "string" || typeof record.url !== "string" || record.url.length > 2048) return [];
    try {
      const url = new URL(record.url);
      if ((url.protocol !== "http:" && url.protocol !== "https:") || url.username || url.password) return [];
    } catch { return []; }
    return [{ title: record.title.slice(0, 300), url: record.url }];
  });
  return {
    ...(trusted ? { webSearchTrusted: "provider_receipt_v1" } : {}),
    webSearch: {
      provider: source.provider.slice(0, 80),
      ...(typeof source.count === "number" && Number.isSafeInteger(source.count) && source.count >= 0 && source.count <= 1_000_000 ? { count: source.count } : {}),
      sources,
    },
  };
}

export function timelineCallFields(payload: ChatTimelineEvent["payload"]) {
  const callEventId = boundedTimelineText(payload.callEventId, 180);
  const batchActionId = boundedTimelineText(payload.batchActionId, 96);
  const correctionForActionId = boundedTimelineText(payload.correctionForActionId, 96);
  const targetLabel = boundedTimelineText(payload.targetLabel, 160);
  const projectLabel = boundedTimelineText(payload.projectLabel, 160);
  const startedAt = boundedTimelineText(payload.startedAt, 80);
  return {
    ...(callEventId ? { callEventId } : {}),
    ...(batchActionId ? { batchActionId } : {}),
    ...(correctionForActionId ? { correctionForActionId } : {}),
    ...(targetLabel ? { targetLabel } : {}),
    ...(projectLabel ? { projectLabel } : {}),
    ...(Number.isInteger(payload.targetCount) && payload.targetCount! > 0 && payload.targetCount! <= 1_000_000
      ? { targetCount: payload.targetCount } : {}),
    ...(startedAt ? { startedAt } : {}),
    ...(Number.isInteger(payload.fileTargetId) ? { fileTargetId: payload.fileTargetId } : {}),
  };
}

export function normalizeSubAgentTimelineMetadata(payload: Record<string, unknown>) {
  const subagentRole = boundedTimelineText(payload.subagentRole, 120);
  const subagentProvider = boundedTimelineText(payload.subagentProvider, 80);
  const subagentModel = boundedTimelineText(payload.subagentModel, 160);
  const subagentThinkingLevel = boundedTimelineText(payload.subagentThinkingLevel, 80);
  const subagentReportedModel = boundedTimelineText(payload.subagentReportedModel, 160);
  return {
    ...(subagentRole ? { subagentRole } : {}),
    ...(subagentProvider ? { subagentProvider } : {}),
    ...(subagentModel ? { subagentModel } : {}),
    ...(subagentThinkingLevel ? { subagentThinkingLevel } : {}),
    ...(subagentReportedModel ? { subagentReportedModel } : {}),
  };
}

function nonnegativeInteger(value: unknown): number | undefined {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : undefined;
}

export function normalizeRuntimePauseStatus(value: unknown): RuntimePauseStatus | undefined {
  if (!value || typeof value !== "object") return undefined;
  const pause = value as Partial<RuntimePauseStatus>;
  const limit = nonnegativeInteger(pause.limit);
  if (pause.reason !== "model_turn_budget_exhausted" || !limit || typeof pause.canResume !== "boolean") return undefined;
  return { reason: pause.reason, limit, canResume: pause.canResume };
}

export function normalizeRuntimeOutputTruncation(value: unknown): RuntimeOutputTruncation | undefined {
  if (!value || typeof value !== "object") return undefined;
  const state = value as Partial<RuntimeOutputTruncation>;
  const extensions = nonnegativeInteger(state.extensions);
  if (state.reason !== "output_limit_exhausted" || !extensions) return undefined;
  return { reason: state.reason, extensions };
}

export function normalizeRuntimeToolPagination(value: unknown): RuntimeToolPagination | undefined {
  if (!value || typeof value !== "object") return undefined;
  const page = value as Partial<RuntimeToolPagination>;
  if (typeof page.hasMore !== "boolean") return undefined;
  const offset = nonnegativeInteger(page.offset);
  const returnedItems = nonnegativeInteger(page.returnedItems);
  const totalItems = nonnegativeInteger(page.totalItems);
  const textLength = nonnegativeInteger(page.textLength);
  const totalChars = nonnegativeInteger(page.totalChars);
  const remainingPages = nonnegativeInteger(page.remainingPages);
  const sourceKey = typeof page.sourceKey === "string" && /^[A-Za-z0-9_.:-]{1,160}$/.test(page.sourceKey) ? page.sourceKey : undefined;
  return {
    hasMore: page.hasMore,
    ...(offset !== undefined ? { offset } : {}),
    ...(returnedItems !== undefined ? { returnedItems } : {}),
    ...(totalItems !== undefined ? { totalItems } : {}),
    ...(textLength !== undefined ? { textLength } : {}),
    ...(totalChars !== undefined ? { totalChars } : {}),
    ...(page.hasMore && remainingPages ? { remainingPages } : {}),
    ...(sourceKey ? { sourceKey } : {}),
  };
}

export function normalizeTimelineCaptures(value: unknown): NonNullable<ChatTimelineEvent["payload"]["captures"]> {
  if (!Array.isArray(value)) return [];
  return value.slice(0, 32).flatMap((capture) => {
    const preview = capture?.preview;
    if (preview?.schema !== "vrcforge.scene_capture_preview.v1" || preview.mimeType !== "image/png"
      || typeof preview.resourceUri !== "string" || preview.resourceUri.length > 2048) return [];
    return [{
      angle: String(capture.angle || "").slice(0, 80),
      preview: { schema: preview.schema, mimeType: preview.mimeType,
        captureId: String(preview.captureId || ""), resourceUri: preview.resourceUri },
    }];
  });
}

export function normalizeTimelineAuthorRole(value: unknown): ChatTimelineEvent["payload"]["authorRole"] {
  return value === "model" || value === "runtime" ? value : undefined;
}

/** Accept only the server's bounded, non-CoT timeline projection. */
export function normalizeAgentRuntimeTimelineEvent(value: unknown, archived = false): ChatTimelineEvent | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const source = value as Record<string, unknown>;
  const id = boundedTimelineText(source.id, 180);
  const timestamp = boundedTimelineText(source.timestamp, 80);
  const kind = boundedTimelineText(source.kind, 40) as ChatTimelineEventKind | undefined;
  const sequence = Number(source.sequence);
  if (!id || (!timestamp && !archived) || !kind || !AGENT_RUNTIME_TIMELINE_KINDS.has(kind)
    || !Number.isFinite(sequence) || sequence < 0) return undefined;
  const rawPayload = source.payload && typeof source.payload === "object" && !Array.isArray(source.payload)
    ? source.payload as Record<string, unknown>
    : {};
  if (kind === "reasoning") {
    const itemId = boundedTimelineText(rawPayload.itemId, 180);
    const { regime, durationMs, providerRequestIndex } = rawPayload;
    const summary = typeof rawPayload.summary === "string" ? rawPayload.summary.slice(0, 16384) : "";
    if (!itemId || !summary.trim() || (regime !== "raw" && regime !== "summary")) return undefined;
    return { id, sequence, timestamp: timestamp || "", kind, payload: { itemId, regime, summary,
      ...(typeof durationMs === "number" && durationMs >= 0 ? { durationMs } : {}),
      ...(typeof providerRequestIndex === "number" ? { providerRequestIndex } : {}),
      ...(rawPayload.status === "cancelled" ? { status: "cancelled" } : {}),
    } };
  }
  const ref = rawPayload.detailRef as ChatTimelineEvent["payload"]["detailRef"];
  const subagentStatus = boundedTimelineText(rawPayload.subagentStatus, 40);
  const dispatchBatchId = kind === "subagent" ? boundedTimelineText(rawPayload.dispatchBatchId, 160) : undefined;
  const messageId = boundedTimelineText(rawPayload.messageId, 180);
  const authorRole = normalizeTimelineAuthorRole(rawPayload.authorRole);
  const phase = boundedTimelineText(rawPayload.phase, 80);
  const summary = kind === "assistant" && typeof rawPayload.summary === "string"
    ? rawPayload.summary
    : boundedTimelineText(rawPayload.summary, 1000);
  const captures = kind === "tool_result" ? normalizeTimelineCaptures(rawPayload.captures) : [];
  const pagination = kind === "tool_result" ? normalizeRuntimeToolPagination(rawPayload.pagination) : undefined;
  return {
    id,
    sequence,
    timestamp: timestamp || "",
    kind,
    payload: {
      ...(boundedTimelineText(rawPayload.label, 160) ? { label: boundedTimelineText(rawPayload.label, 160) } : {}),
      ...(summary ? { summary } : {}),
      ...(boundedTimelineText(rawPayload.status, 80) ? { status: boundedTimelineText(rawPayload.status, 80) } : {}),
      ...(boundedTimelineText(rawPayload.tool, 160) ? { tool: boundedTimelineText(rawPayload.tool, 160) } : {}),
      ...(phase ? { phase } : {}),
      ...(messageId ? { messageId } : {}),
      ...(authorRole ? { authorRole } : {}),
      ...(boundedTimelineText(rawPayload.actionId, 96) ? { actionId: boundedTimelineText(rawPayload.actionId, 96) } : {}),
      ...(ref ? { detailRef: {
        sessionId: ref.sessionId, turnId: ref.turnId, clientTurnId: ref.clientTurnId, eventId: ref.eventId,
        stepIndex: ref.stepIndex, chatId: ref.chatId, itemId: ref.itemId, projectPath: ref.projectPath,
      } } : {}),
      ...(pagination ? { pagination } : {}),
      ...(captures.length ? { captures } : {}),
      ...(kind === "tool_result" ? timelineWebSearchFields(rawPayload) : {}),
      ...(subagentStatus && SUBAGENT_STATUSES.has(subagentStatus as "created" | "started" | "completed" | "failed")
        ? { subagentStatus: subagentStatus as "created" | "started" | "completed" | "failed" }
        : {}),
      ...(dispatchBatchId ? { dispatchBatchId } : {}),
      ...timelineCallFields(rawPayload),
      ...normalizeSubAgentTimelineMetadata(rawPayload),
    },
  };
}

// Symbol state survives in-memory snapshot spreads but never serializes with a chat.
export const liveReasoning = Symbol("liveReasoning");
export type ReasoningPart = { itemId: string; regime: "raw" | "summary"; summary: string; done?: boolean; durationMs?: number };
type StreamingConversationItem = Extract<ConversationItem, { type: "streaming" }> & { [liveReasoning]?: ReasoningPart[] };

export function visibleParts(item: StreamingConversationItem) {
  return item[liveReasoning];
}
type AgentConversationItem = Extract<ConversationItem, { type: "agent" }>;

const PROVIDER_WAIT_WINDOW_MS = 60_000;
const PROVIDER_WAIT_WINDOW_MAX = 5;

/** Time fallback only: this never claims that a provider retry occurred. */
export function providerWaitingWindow(startedAt: string | undefined, nowMs = Date.now()): number | undefined {
  const startedMs = startedAt ? Date.parse(startedAt) : Number.NaN;
  if (!Number.isFinite(startedMs)) return undefined;
  const windows = Math.floor(Math.max(0, nowMs - startedMs) / PROVIDER_WAIT_WINDOW_MS);
  return windows > 0 ? Math.min(PROVIDER_WAIT_WINDOW_MAX, windows) : undefined;
}

export type CancelledStreamingTurnOptions = {
  sessionId?: string;
  cancelledText: string;
  elapsedSeconds: number;
  completedAt?: string;
};

/** Whole-turn wall-clock duration used by the transient conversation card. */
export function elapsedSecondsSince(startedAt: string | undefined, nowMs = Date.now()): number | undefined {
  const startedMs = startedAt ? Date.parse(startedAt) : Number.NaN;
  if (!Number.isFinite(startedMs)) return undefined;
  return Math.max(0, Math.round((nowMs - startedMs) / 1000));
}

/** Derive a durable turn duration from public runtime event timestamps. */
export function elapsedSecondsFromTimeline(events: Array<{ timestamp?: string }> | undefined): number | undefined {
  const times = (events || []).map((event) => typeof event.timestamp === "string" ? Date.parse(event.timestamp) : Number.NaN).filter(Number.isFinite);
  if (!times.length) return undefined;
  const start = Math.min(...times);
  const end = Math.max(...times);
  if (end <= start) return undefined;
  return Math.max(0, Math.round((end - start) / 1000));
}

type Timeline = ChatTimelineEvent[];
export type TimedRuntimeDelta = { delta: AgentRuntimeDeltaEvent; nowIso: string };
export type LiveTimelineWriter = { unpublished?: Timeline };

const timelinePositions = new WeakMap<Timeline, Map<string, number>>();

function compareEvents(left: ChatTimelineEvent, right: ChatTimelineEvent) {
  return left.sequence - right.sequence || left.timestamp.localeCompare(right.timestamp) || left.id.localeCompare(right.id);
}

/** A private writer for one publication. Readers of earlier arrays retain their snapshot. */
function editTimeline(previous: Timeline = [], writer?: LiveTimelineWriter) {
  const events = writer?.unpublished === previous ? previous : previous.slice();
  if (writer) writer.unpublished = events;
  let positions = timelinePositions.get(previous);
  if (positions) {
    // Transfer the index to the new branch. Replaying from the old snapshot builds its own index.
    timelinePositions.delete(previous);
  } else {
    if (events.some((event, index) => index > 0 && compareEvents(events[index - 1], event) > 0)) {
      events.sort(compareEvents);
    }
    positions = new Map(events.map((event, index) => [event.id, index]));
  }
  const indexById = positions;
  timelinePositions.set(events, indexById);
  function reindex(start: number) {
    for (let index = start; index < events.length; index++) indexById.set(events[index].id, index);
  }
  function put(event: ChatTimelineEvent) {
    const old = indexById.get(event.id);
    if (old !== undefined) {
      const before = events[old];
      const payload = { ...before.payload, ...event.payload };
      // Keep the author across sparse updates, but never carry an old host summary into a new assistant fragment.
      if (event.kind === "assistant" && before.payload.authorRole === "runtime" && !event.payload.summary) delete payload.summary;
      event = { ...before, ...event, payload };
      if (compareEvents(before, event) === 0) {
        events[old] = event;
        return event;
      }
      events.splice(old, 1);
    }
    const end = events.length;
    if (!end || compareEvents(events[end - 1], event) <= 0) {
      events.push(event);
      if (old === undefined) indexById.set(event.id, end);
      else reindex(old);
      return event;
    }
    let lo = 0;
    let hi = end;
    while (lo < hi) {
      const mid = lo + Math.floor((hi - lo) / 2);
      if (compareEvents(events[mid], event) <= 0) lo = mid + 1;
      else hi = mid;
    }
    events.splice(lo, 0, event);
    reindex(Math.min(old ?? lo, lo));
    return event;
  }
  return { events, put };
}

function phaseFromCompactionEvent(
  event: ChatTimelineEvent, stream: StreamingConversationItem, timeline: Timeline | undefined,
): AgentRuntimePhase | undefined {
  // The ledger omits the transient phase. Use the latest ordered fact and
  // keep live request timing authoritative when an older page arrives late.
  if (timeline?.some(other => other.kind === "context_compaction"
    && (other.sequence > event.sequence || (other.sequence === event.sequence && (other.id !== event.id || stream.phase))))) return undefined;
  const status = event.payload.status;
  if (status === "started") {
    if (stream.phase && stream.phase !== "preparing" && stream.phase !== "compacting_context"
      && !(Date.parse(event.timestamp) > Date.parse(stream.phaseStartedAt || ""))) return undefined;
    return "compacting_context";
  }
  if (stream.phase === "compacting_context" && (status === "completed" || status === "failed" || status === "cancelled")) {
    return "preparing";
  }
}

/** Apply queued transport updates in arrival order and publish one immutable turn snapshot. */
export function applyAgentRuntimeDeltaBatch(
  item: StreamingConversationItem,
  updates: readonly TimedRuntimeDelta[],
  writer?: LiveTimelineWriter,
): StreamingConversationItem {
  if (item.stopRequested) return item;
  let next = item;
  let timeline: ReturnType<typeof editTimeline> | undefined;
  let textParts: string[] | undefined;
  let textPrefix = item.text;
  for (const { delta, nowIso } of updates) {
    if ((delta.clientTurnId && delta.clientTurnId !== item.clientTurnId)
      || (next.turnId && delta.turnId && next.turnId !== delta.turnId)
      || (next.sessionId && delta.sessionId && next.sessionId !== delta.sessionId)) continue;
    if (delta.contextUsage) {
      const sequence = delta.contextUsage.snapshotSequence;
      if (delta.clientTurnId !== item.clientTurnId || !delta.turnId
        || (next.turnId && delta.turnId !== next.turnId)
        || (next.sessionId && delta.sessionId !== next.sessionId)
        || sequence === undefined || sequence <= (next.contextUsage?.snapshotSequence ?? 0)) continue;
      if (next === item) next = { ...item };
      next.turnId = delta.turnId;
      next.contextUsage = delta.contextUsage;
      continue;
    }
    if (delta.turnSeq !== undefined && delta.turnSeq <= (next.turnSeq ?? 0)) continue;
    const suppliedPhase = normalizeAgentRuntimePhase(delta.phase);
    const event = normalizeAgentRuntimeTimelineEvent(delta.timelineEvent);
    const facts = timeline?.events ?? next.timeline;
    const call = event && ["tool_call", "command", "file_edit"].includes(event.kind)
      && ["prepared", "started", "dispatched", "running", "pending", ""].includes(event.payload.status || "");
    // A page recovered after reconnect can precede an already visible result or request.
    const historical = event && !delta.turnSeq && (call || event.kind === "tool_result") && (
      facts?.some(other => other.kind !== "phase" && other.sequence > event.sequence)
      || (next.phase !== "preparing" && next.phase !== "running_tool"
        && Date.parse(event.timestamp) < Date.parse(next.phaseStartedAt || "")));
    const tool = !historical && call
      ? event.payload.batchActionId ? "call_batch" : event.payload.tool || event.payload.label || event.kind
      : delta.runningTool;
    const phase = historical ? undefined : tool ? "running_tool" : event?.kind === "context_compaction"
      ? phaseFromCompactionEvent(event, next, timeline?.events ?? next.timeline)
      : suppliedPhase;
    const request = delta.providerRequestIndex;
    const newerRequest = request !== undefined && (next.providerRequestIndex === undefined || request > next.providerRequestIndex);
    if (request !== undefined && next.providerRequestIndex !== undefined && request < next.providerRequestIndex) continue;
    // Only a fresh request start can supersede a tool whose result was missed.
    if (phase === "waiting_for_model" && next.phase === "running_tool"
      && !(newerRequest && delta.providerRequestStarted)) continue;
    // Only an ordered start can open compaction. Activity alone cannot reopen it,
    // even when a delayed transport update lacks a request index.
    if (phase === "compacting_context" && event?.kind !== "context_compaction" && next.phase !== phase) continue;
    if (request !== undefined && phase === "waiting_for_model" && !newerRequest
      && (delta.providerRequestStarted || next.phase !== phase)) continue;
    if (next === item) next = { ...item };
    if (delta.turnSeq !== undefined) next.turnSeq = delta.turnSeq;
    if (newerRequest) next.providerRequestIndex = request;
    if (event?.kind === "assistant" && delta.authorRole && !event.payload.authorRole) event.payload.authorRole = delta.authorRole;
    // A replayed tool call updates the live indicator without reporting a new phase.
    // Compaction already has its own event in the ledger.
    const recordPhase = phase && phase === suppliedPhase && phase !== "compacting_context"
      && phase !== next.phase && event?.kind !== "context_compaction";
    let storedEvent: ChatTimelineEvent | undefined;
    if (event || recordPhase) {
      timeline ??= editTimeline(item.timeline, writer);
      if (event) storedEvent = timeline.put(event);
      if (recordPhase) {
        const sequence = (timeline.events.at(-1)?.sequence ?? -1) + 1;
        timeline.put({ id: `phase-${item.clientTurnId}-${sequence}`, sequence, timestamp: nowIso,
          kind: "phase", payload: { phase, label: phase.replace(/_/g, " ") } });
      }
    }
    if (historical) continue;
    const changedTool = tool && (tool !== next.runningTool || (call && event.id !== next.activeCallId));
    if (event?.kind === "tool_result" && (!event.payload.callEventId || event.payload.callEventId === next.activeCallId)) {
      next.activeCallId = undefined;
      next.runningTool = undefined;
      if (next.phase === "running_tool") {
        next.phase = undefined;
        next.phaseStartedAt = undefined;
      }
    }
    if (phase === "running_tool") {
      if (tool) next.runningTool = tool;
      if (call) next.activeCallId = event.id;
    } else if (phase) {
      next.runningTool = undefined;
      next.activeCallId = undefined;
    }
    const text = delta.authorRole === "runtime" || storedEvent?.payload.authorRole === "runtime" ? "" : delta.textDelta || "";
    const effective = phase || next.phase;
    const startingProvider = effective === "waiting_for_model"
      && (next.phase !== "waiting_for_model" || (newerRequest && (delta.providerRequestStarted || delta.activity)));
    if (startingProvider) {
      textPrefix = "";
      textParts = [];
    }
    const execution = event && ["tool_call", "tool_result", "command", "file_edit", "subagent"].includes(event.kind);
    // A summary describes the current step. The recorded timeline keeps every item for review.
    if (next[liveReasoning] && (startingProvider || execution || text || event?.kind === "assistant"
      || (phase && phase !== "waiting_for_model") || delta.providerRetry || delta.done)) {
      next[liveReasoning] = next[liveReasoning].filter(p => p.regime === "raw");
    }
    const part = delta.reasoningDelta;
    if (part && (part.regime === "raw" || part.regime === "summary") && typeof part.itemId === "string"
      && part.itemId.trim() && part.itemId.length <= 180) {
      const parts = next[liveReasoning]?.slice() ?? [];
      const index = parts.findIndex(p => p.itemId === part.itemId);
      const previous = parts[index];
      const summary = ((previous?.summary || "") + (typeof part.delta === "string" ? part.delta : "")).slice(0, 16384);
      if (summary) {
        parts[index < 0 ? parts.length : index] = { itemId: part.itemId, regime: part.regime, summary,
          done: previous?.done || part.done === true };
        next[liveReasoning] = part.regime === "summary" && index < 0
          ? parts.filter(p => p.regime === "raw" || p.itemId === part.itemId) : parts;
      }
    }
    if (next[liveReasoning] && event?.kind === "reasoning" && event.payload.regime === "raw") {
      next[liveReasoning] = next[liveReasoning].filter(p => p.itemId !== event.payload.itemId);
    }
    if (next[liveReasoning] && (text || event?.kind === "assistant")) {
      next[liveReasoning] = next[liveReasoning].map(p => p.done ? p : { ...p, done: true });
    }
    if (text) (textParts ??= []).push(text);
    const activity = delta.activity === true || (event && event.kind !== "context_compaction") || Boolean(delta.providerRetry);
    if (execution) next.providerLastActivityAt = undefined;
    else if (effective === "waiting_for_model") {
      if (activity || startingProvider) next.providerLastActivityAt = nowIso;
    } else if (phase === "compacting_context" && delta.activity === true) next.providerLastActivityAt = nowIso;
    else if (phase || text) next.providerLastActivityAt = undefined;
    const compactionStartedAt = phase === "compacting_context" && event?.kind === "context_compaction" ? event.timestamp : undefined;
    if (changedTool || compactionStartedAt || startingProvider || (phase && phase !== next.phase) || (text && !phase && next.phase !== "receiving_response")) {
      next.phaseStartedAt = compactionStartedAt || (call && (event.payload.startedAt || event.timestamp)) || nowIso;
    }
    next.providerResponding = effective === "waiting_for_model" && !execution && !delta.providerRetry && !text
      && (delta.activity === true || (!phase && next.providerResponding));
    next.providerRetry = effective === "compacting_context" ? undefined : delta.providerRetry
      || (startingProvider || delta.activity === true || (phase && phase !== "waiting_for_model") ? undefined : next.providerRetry);
    next.phase = phase || (text ? "receiving_response" : next.phase);
    Object.assign(next, runtimeTurnLineage(delta));
  }
  if (timeline) next.timeline = timeline.events;
  if (textParts) next.text = textPrefix + textParts.join("");
  return next;
}

export function applyAgentRuntimeDeltaToStreamingItem(
  item: StreamingConversationItem, delta: AgentRuntimeDeltaEvent, nowIso = new Date().toISOString(),
): StreamingConversationItem {
  return applyAgentRuntimeDeltaBatch(item, [{ delta, nowIso }]);
}

/**
 * Recover dialogue already received from the model. A planner's summary is
 * internal, even if the stream ends before it emits an explicit reply.
 */
function partialDialogueText(raw: string): string {
  const text = raw.trimStart();
  if (text.startsWith("{") && /"action"\s*:\s*"reply"/.test(text)) return extractReplyTextFromPartialJson(text);
  if (text.startsWith("{") || text.startsWith("[")) return "";
  return raw;
}

/**
 * Settle an aborted live turn without discarding its bounded runtime facts.
 * The safe tool timeline remains durable and auditable, and the partial model
 * dialogue retains the public text already seen before the stop.
 */
export function finalizeCancelledStreamingTurn(
  item: StreamingConversationItem,
  options: CancelledStreamingTurnOptions,
): AgentConversationItem {
  const timeline = [...(item.timeline || [])];
  const sessionId = options.sessionId || "";
  const partialDialogue = partialDialogueText(item.text);
  return {
    id: `cancelled-${item.clientTurnId}`,
    type: "agent",
    response: {
      ...runtimeTurnLineage(item),
      ok: false,
      status: "cancelled",
      session_id: sessionId,
      sessionId,
      turn_id: item.clientTurnId,
      turnId: item.clientTurnId,
      clientTurnId: item.clientTurnId,
      observe: {},
      plan: {
        summary: options.cancelledText,
        reply: partialDialogue,
        ...(partialDialogue && !timeline.some(event => event.kind === "assistant"
          && event.payload.authorRole !== "runtime" && event.payload.summary === partialDialogue)
          ? { publicMessages: [{ id: `streamed-${item.clientTurnId}`, text: partialDialogue, phase: "final_answer" as const }] }
          : {}),
        planner: "runtime",
        plannerLabel: item.providerLabel,
        shellNeeded: false,
        nextStep: "cancelled",
      },
    },
    timeline,
    elapsedSeconds: Math.max(0, options.elapsedSeconds),
    providerLabel: item.providerLabel,
    model: item.model,
    ...(options.completedAt ? { completedAt: options.completedAt } : {}),
  };
}

export function finalizeInterruptedStreamingTurn(
  item: StreamingConversationItem,
  options: CancelledStreamingTurnOptions & { stopAcknowledgement?: { unityWriteMayHaveExecuted: boolean } },
): AgentConversationItem {
  const placeholder = finalizeCancelledStreamingTurn(item, options);
  const { response } = placeholder;
  return {
    ...placeholder,
    id: `interrupted-${item.clientTurnId}`,
    response: {
      ...response,
      status: "interrupted",
      continuationSource: "foreground_interrupted",
      ...(options.stopAcknowledgement ? { dispatchStopped: true, ...options.stopAcknowledgement } : {}),
      turnId: item.turnId || "",
      turn_id: item.turnId || "",
      plan: {
        ...response.plan,
        summary: "",
        nextStep: "interrupted",
      },
    },
  };
}

export function extractReplyTextFromPartialJson(value: string): string {
  return extractDialogueTextFromPartialJson(value).text;
}

export function extractDialogueTextFromPartialJson(value: string): { field: string; text: string } {
  const text = extractJsonStringField(value, "reply");
  return text ? { field: "reply", text } : { field: "", text: "" };
}

function extractJsonStringField(value: string, field: string): string {
  const marker = `"${field}"`;
  let searchFrom = 0;
  let colonIndex = -1;
  while (true) {
    const markerIndex = value.indexOf(marker, searchFrom);
    if (markerIndex < 0) {
      return "";
    }
    let cursor = markerIndex + marker.length;
    while (cursor < value.length && /\s/.test(value[cursor])) {
      cursor += 1;
    }
    if (value[cursor] === ":") {
      colonIndex = cursor;
      break;
    }
    searchFrom = markerIndex + marker.length;
  }
  let quoteIndex = colonIndex + 1;
  while (quoteIndex < value.length && /\s/.test(value[quoteIndex])) {
    quoteIndex += 1;
  }
  if (value[quoteIndex] !== '"') {
    return "";
  }

  let output = "";
  let escaped = false;
  for (let index = quoteIndex + 1; index < value.length; index += 1) {
    const char = value[index];
    if (escaped) {
      output += decodeJsonStringEscape(char);
      escaped = false;
      continue;
    }
    if (char === "\\") {
      escaped = true;
      continue;
    }
    if (char === '"') {
      break;
    }
    output += char;
  }
  return output;
}

function decodeJsonStringEscape(char: string): string {
  switch (char) {
    case "n":
      return "\n";
    case "r":
      return "\r";
    case "t":
      return "\t";
    case '"':
      return '"';
    case "\\":
      return "\\";
    case "/":
      return "/";
    default:
      return char;
  }
}
