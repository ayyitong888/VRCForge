import { isExternalRuntimeStream, QUESTION_CONTINUATION_STREAM_PREFIX } from "./runtime-stream-owner";
import { useCallback, useSyncExternalStore } from "react";
import { applyAgentRuntimeDeltaBatch, type AgentRuntimeDeltaEvent, type LiveTimelineWriter, type TimedRuntimeDelta } from "./chat-streaming";
import type { ChatThread, ConversationItem } from "./chat-types";

type Stream = Extract<ConversationItem, { type: "streaming" }>;
type Channel = { snapshot: Stream; writer: LiveTimelineWriter; pending: TimedRuntimeDelta[]; listeners: Set<() => void>; frame?: number };
const channels = new WeakMap<Stream, Channel>();
const owners = new WeakMap<ConversationItem[], Map<string, Stream>>();

export function activeTurn(items: ConversationItem[], clientTurnId: string): Stream | undefined {
  let index = owners.get(items);
  if (!index) {
    index = new Map();
    for (const item of items) {
      if (item.type !== "streaming") continue;
      const owner = index.get(item.clientTurnId);
      if (!owner || (isExternalRuntimeStream(owner) && !isExternalRuntimeStream(item))) index.set(item.clientTurnId, item);
    }
    owners.set(items, index);
  }
  return index.get(clientTurnId);
}

/** Meter and process-group owners need a chat update only when their inputs change. */
export function changesTurnContext(item: Stream, delta: AgentRuntimeDeltaEvent) {
  const revealsQueuedQuestion = item.id.startsWith(QUESTION_CONTINUATION_STREAM_PREFIX)
    && !item.phase && !item.text && !item.timeline?.length && (delta.phase || delta.textDelta || delta.timelineEvent);
  return Boolean(revealsQueuedQuestion || delta.contextUsage || (delta.parentTurnId && item.parentTurnId !== delta.parentTurnId)
    || (delta.parentClientTurnId && item.parentClientTurnId !== delta.parentClientTurnId)
    || (delta.continuationSource && item.continuationSource !== delta.continuationSource));
}

function channel(item: Stream): Channel {
  let state = channels.get(item);
  if (!state) {
    state = { snapshot: item, writer: {}, pending: [], listeners: new Set() };
    channels.set(item, state);
  }
  return state;
}

function drain(state: Channel) {
  if (state.pending.length) {
    state.snapshot = applyAgentRuntimeDeltaBatch(state.snapshot, state.pending, state.writer);
    state.pending = [];
  }
  return state.snapshot;
}

export function publishRuntimeTurnDelta(item: Stream, delta: AgentRuntimeDeltaEvent) {
  const state = channel(item);
  state.pending.push({ delta, nowIso: new Date().toISOString() });
  const publish = () => {
    state.frame = undefined;
    drain(state);
    for (const listener of state.listeners) listener();
  };
  if (!state.listeners.size || typeof requestAnimationFrame === "undefined" || document.hidden) {
    if (state.frame !== undefined) cancelAnimationFrame(state.frame);
    publish();
  } else if (state.frame === undefined) state.frame = requestAnimationFrame(publish);
}

export function useRuntimeTurnValue<T extends ConversationItem, R>(item: T, select: (item: T) => R): R {
  const state = item.type === "streaming" ? channel(item) : undefined;
  const subscribe = useCallback((listener: () => void) => {
    state?.listeners.add(listener);
    return () => { state?.listeners.delete(listener); };
  }, [state]);
  return useSyncExternalStore(subscribe, () => {
    if (state) state.writer.unpublished = undefined;
    return select((state?.snapshot ?? item) as T);
  }, () => select(item));
}

/** An explicit chat edit/receipt sees every delta received before it, even before React paints. */
export function materializeLiveTurns(chat: ChatThread): ChatThread {
  let items: ConversationItem[] | undefined;
  chat.items.forEach((item, index) => {
    const state = item.type === "streaming" && channels.get(item);
    if (!state) return;
    const snapshot = drain(state);
    state.writer.unpublished = undefined;
    if (snapshot !== item) (items ??= chat.items.slice())[index] = snapshot;
  });
  return items ? { ...chat, items } : chat;
}
