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
  authorRole?: ChatTimelineEvent["payload"]["authorRole"];
  phase?: string;
  timelineEvent?: unknown;
  activity?: boolean;
  done?: boolean;
  providerRetry?: AgentProviderRetryState;
  contextUsage?: AgentContextUsage;
  consumedSteerInputIds?: string[];
};

export type AgentProviderRetryState = {
  attempt: number;
  max: number;
  reason?: "connection" | "timeout" | "rate_limit" | "capacity";
  statusCode?: number;
  terminal?: "NO_MORE_RETRY";
};

export type AgentRuntimePhase =
  | "preparing"
  | "waiting_for_model"
  | "receiving_response"
  | "running_tool"
  | "waiting_for_approval"
  | "verifying";

const AGENT_RUNTIME_PHASES = new Set<AgentRuntimePhase>([
  "preparing",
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
  "planner",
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
export function normalizeAgentRuntimeTimelineEvent(value: unknown): ChatTimelineEvent | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const source = value as Record<string, unknown>;
  const id = boundedTimelineText(source.id, 180);
  const timestamp = boundedTimelineText(source.timestamp, 80);
  const kind = boundedTimelineText(source.kind, 40) as ChatTimelineEventKind | undefined;
  const sequence = Number(source.sequence);
  if (!id || !timestamp || !kind || !AGENT_RUNTIME_TIMELINE_KINDS.has(kind)
    || !Number.isFinite(sequence) || sequence < 0) return undefined;
  const rawPayload = source.payload && typeof source.payload === "object" && !Array.isArray(source.payload)
    ? source.payload as Record<string, unknown>
    : {};
  const subagentStatus = boundedTimelineText(rawPayload.subagentStatus, 40);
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
    timestamp,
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
      ...(pagination ? { pagination } : {}),
      ...(captures.length ? { captures } : {}),
      ...(subagentStatus && SUBAGENT_STATUSES.has(subagentStatus as "created" | "started" | "completed" | "failed")
        ? { subagentStatus: subagentStatus as "created" | "started" | "completed" | "failed" }
        : {}),
    },
  };
}

type StreamingConversationItem = Extract<ConversationItem, { type: "streaming" }>;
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

/**
 * Apply one bounded Runtime delta to its owning transient Agent card.
 * Provider reasoning never enters this projection. Same-id events update in
 * place; call/result occurrence merging remains the timeline presenter's job.
 */
export function applyAgentRuntimeDeltaToStreamingItem(
  item: StreamingConversationItem,
  delta: AgentRuntimeDeltaEvent,
  nowIso = new Date().toISOString(),
): StreamingConversationItem {
  if (item.stopRequested) return item;
  if (delta.contextUsage) {
    const sequence = delta.contextUsage.snapshotSequence;
    if (delta.clientTurnId !== item.clientTurnId || !delta.turnId
      || (item.turnId && delta.turnId !== item.turnId)
      || (item.sessionId && delta.sessionId !== item.sessionId)
      || sequence === undefined || sequence <= (item.contextUsage?.snapshotSequence ?? 0)) return item;
    return { ...item, turnId: delta.turnId, contextUsage: delta.contextUsage };
  }
  const phase = normalizeAgentRuntimePhase(delta.phase);
  const timelineEvent = normalizeAgentRuntimeTimelineEvent(delta.timelineEvent);
  if (timelineEvent?.kind === "assistant" && delta.authorRole && !timelineEvent.payload.authorRole) {
    timelineEvent.payload.authorRole = delta.authorRole;
  }
  const timeline = [...(item.timeline || [])];
  if (timelineEvent) {
    const existing = timeline.findIndex((event) => event.id === timelineEvent.id);
    if (existing >= 0) {
      const previousAuthor = timeline[existing].payload.authorRole;
      if (previousAuthor && !timelineEvent.payload.authorRole) timelineEvent.payload.authorRole = previousAuthor;
      timeline[existing] = timelineEvent;
    }
    else timeline.push(timelineEvent);
    timeline.sort((left, right) => left.sequence - right.sequence
      || left.timestamp.localeCompare(right.timestamp)
      || left.id.localeCompare(right.id));
  }
  const textDelta = delta.authorRole === "runtime" || timelineEvent?.payload.authorRole === "runtime" ? "" : delta.textDelta || "";
  if (phase && item.phase !== phase) {
    const sequence = timeline.reduce((max, event) => Math.max(max, event.sequence), -1) + 1;
    timeline.push({
      id: `phase-${item.clientTurnId}-${sequence}`,
      sequence,
      timestamp: nowIso,
      kind: "phase",
      payload: { phase, label: phase.replace(/_/g, " ") },
    });
  }
  const executionEvent = timelineEvent && ["tool_call", "tool_result", "command", "file_edit", "subagent"].includes(timelineEvent.kind);
  const effectivePhase = phase || item.phase;
  const enteringProviderCall = effectivePhase === "waiting_for_model" && item.phase !== "waiting_for_model";
  const safeProviderActivity = delta.activity === true || Boolean(timelineEvent) || Boolean(delta.providerRetry);
  const providerLastActivityAt = executionEvent
    ? undefined
    : effectivePhase === "waiting_for_model"
      ? safeProviderActivity || enteringProviderCall
        ? nowIso
        : item.providerLastActivityAt
      : phase || textDelta
        ? undefined
        : item.providerLastActivityAt;
  return {
    ...item,
    ...runtimeTurnLineage(delta),
    text: phase === "waiting_for_model" && item.phase !== "waiting_for_model"
      ? textDelta
      : `${item.text}${textDelta}`,
    phase: phase || (textDelta ? "receiving_response" : item.phase),
    timeline,
    providerLastActivityAt,
    providerResponding: effectivePhase === "waiting_for_model" && !executionEvent && !delta.providerRetry && !textDelta
      && (delta.activity === true || (!phase && item.providerResponding)),
    providerRetry: delta.providerRetry || (delta.activity === true || (phase && phase !== "waiting_for_model") ? undefined : item.providerRetry),
  };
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
      timeline,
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
