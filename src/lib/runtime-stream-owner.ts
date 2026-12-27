import type { ChatThread, ConversationItem } from "./chat-types";
import { mergeRuntimeTimelines } from "./chat-timeline-presentation";

export const RUNTIME_ACTIVITY_STREAM_PREFIX = "runtime-activity:";
export const QUESTION_CONTINUATION_STREAM_PREFIX = "question-continuation:";
type Stream = Extract<ConversationItem, { type: "streaming" }>;

export function markRuntimeStreamStopping(chat: ChatThread, clientTurnId: string, stopRequested: boolean): ChatThread {
  const changes = (item: ConversationItem): item is Stream => item.type === "streaming"
    && item.clientTurnId === clientTurnId && Boolean(item.stopRequested) !== stopRequested;
  if (!chat.items.some(changes)) return chat;
  return { ...chat, items: chat.items.map((item) => changes(item) ? { ...item, stopRequested } : item) };
}

export function isExternalRuntimeStream(item: ConversationItem): item is Stream {
  return item.type === "streaming" && (item.id.startsWith(RUNTIME_ACTIVITY_STREAM_PREFIX)
    || item.id.startsWith(QUESTION_CONTINUATION_STREAM_PREFIX));
}

/** A CID has one live owner, irrespective of which observer discovered it first. */
export function coalesceRuntimeTurnStreams(chat: ChatThread, clientTurnId: string): ChatThread {
  const streams = chat.items.filter((item): item is Stream => item.type === "streaming" && item.clientTurnId === clientTurnId);
  if (streams.length < 2) return chat;
  // Foreground sends keep their HTTP lifecycle; observers never take it over.
  const owner = streams.find((item) => !isExternalRuntimeStream(item)) || streams[0];
  const stopping = streams.find((item) => item.stopRequested);
  let merged = owner;
  for (const item of streams) {
    if (item === owner) continue;
    const text = merged.text.startsWith(item.text) ? merged.text
      : item.text.startsWith(merged.text) ? item.text : [merged.text, item.text].filter(Boolean).join("\n");
    const sameTurn = !merged.turnId || !item.turnId || merged.turnId === item.turnId;
    const newer = item.turnSeq !== merged.turnSeq ? (item.turnSeq ?? 0) > (merged.turnSeq ?? 0)
      : !merged.phase || (item.phaseStartedAt || "") > (merged.phaseStartedAt || "");
    const latestPhase = sameTurn && newer ? item : merged;
    const latestRequest = Math.max(merged.providerRequestIndex ?? -1, sameTurn ? item.providerRequestIndex ?? -1 : -1);
    merged = { ...item, ...merged, text, timeline: mergeRuntimeTimelines(item.timeline || [], merged.timeline || []),
      createdAt: merged.createdAt || item.createdAt, phase: latestPhase.phase, phaseStartedAt: latestPhase.phaseStartedAt,
      providerRequestIndex: latestRequest >= 0 ? latestRequest : undefined,
      turnSeq: latestPhase.turnSeq, runningTool: latestPhase.runningTool, activeCallId: latestPhase.activeCallId,
      providerLastActivityAt: latestPhase.providerLastActivityAt,
      providerResponding: latestPhase.providerResponding,
      providerRetry: latestPhase.providerRetry,
      providerLabel: merged.providerLabel || item.providerLabel, model: merged.model || item.model };
  }
  if (stopping) merged = { ...merged, stopRequested: true, text: stopping.text, timeline: stopping.timeline };
  return { ...chat, items: chat.items.flatMap((item) => item.type === "streaming" && item.clientTurnId === clientTurnId
    ? item === owner ? [merged] : [] : [item]) };
}
