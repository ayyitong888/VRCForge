import { useEffect, useMemo } from "react";
import { fetchAgentRunTimeline } from "../lib/api/agent-runtime";
import type { ChatThread, ChatTimelineEvent, ConversationItem } from "../lib/chat-types";
import { isActiveRuntimeRunStatus } from "../lib/runtime-run-status";
import { isFinalAssistantTimelineEvent, materializeRuntimeTimeline, sortAndDedupeTimelineEvents } from "../lib/chat-timeline-presentation";
import { normalizeAgentRuntimeTimelineEvent } from "../lib/chat-streaming";

type TimelineBackfill = {
  version: number;
  events: ChatTimelineEvent[];
  cursors: number[];
  next: number;
  complete: boolean;
  request?: AbortController;
  failedCursor?: number;
};

export type HistoryTimelinePage = {
  key: string;
  loading: boolean;
  failed: boolean;
  complete: boolean;
  hasPrevious: boolean;
  loadFirst: () => void;
  loadMore: () => void;
  loadPrevious: () => void;
  release: () => void;
  subscribe: (listener: () => void) => () => void;
  getVersion: () => number;
  project: (item: ConversationItem) => ConversationItem;
};

function receiptOwner(item: ConversationItem, chat: ChatThread | null) {
  if (!chat || item.type !== "agent" || !item.response.timelineTruncated) return;
  const response = item.response;
  const source = response.timelineSource;
  const sessionId = response.sessionId || response.session_id || "";
  const clientTurnId = response.clientTurnId || "";
  const turnId = response.turnId || response.turn_id || "";
  if (source ? source.itemId !== item.id || source.chatId !== chat.id
    : item.forkInherited || !sessionId || sessionId !== chat.sessionId || !clientTurnId || !turnId) return;
  return { sessionId, clientTurnId, turnId, source, key: JSON.stringify([item.id, sessionId, clientTurnId, turnId, source?.projectPath]) };
}

/** One visible ledger page per expanded receipt. Only cursor positions survive a page turn. */
export function useChatHistoryTimeline(endpoint: string, connected: boolean, chat: ChatThread | null) {
  const scope = JSON.stringify([endpoint, connected, chat?.id, chat?.projectPath, chat?.sessionId]);
  const pages = useMemo(() => new Map<string, TimelineBackfill>(), [scope]);
  const handles = useMemo(() => new WeakMap<ConversationItem, HistoryTimelinePage>(), [scope]);
  const listeners = useMemo(() => new Map<string, Set<() => void>>(), [scope]);
  useEffect(() => () => {
    for (const page of pages.values()) page.request?.abort();
    pages.clear();
    listeners.clear();
  }, [pages, listeners]);

  function timelinePageFor(item: ConversationItem): HistoryTimelinePage | undefined {
    if (!connected) return;
    const cached = handles.get(item);
    if (cached) return cached;
    const owner = receiptOwner(item, chat);
    if (!owner) return;
    const handle = createTimelinePage(endpoint, scope, owner, pages, listeners);
    handles.set(item, handle);
    return handle;
  }

  return { chat, timelinePageFor };
}

function createTimelinePage(
  endpoint: string, scope: string, owner: NonNullable<ReturnType<typeof receiptOwner>>,
  pages: Map<string, TimelineBackfill>, listeners: Map<string, Set<() => void>>,
): HistoryTimelinePage {
  const { key, sessionId, clientTurnId, turnId, source } = owner;
  function redraw() {
    const state = pages.get(key);
    if (state) state.version++;
    listeners.get(key)?.forEach(notify => notify());
  }
  async function load(cursor: number) {
    let page = pages.get(key);
    if (page?.request) return;
    if (!page) {
      page = { version: 0, events: [], cursors: [], next: 0, complete: false };
      pages.set(key, page);
    }
    const request = new AbortController();
    page.request = request;
    delete page.failedCursor;
    redraw();
    try {
      const loaded = await fetchAgentRunTimeline(endpoint, sessionId, clientTurnId, cursor, request.signal, source, turnId);
      if (pages.get(key) !== page || request.signal.aborted) return;
      if (!loaded.ok || !loaded.run || (!source && (loaded.run.sessionId !== sessionId ||
        loaded.run.clientTurnId !== clientTurnId || loaded.run.turnId !== turnId)) ||
        !Number.isInteger(loaded.nextSequence) || loaded.nextSequence < cursor + Number(loaded.hasMore)) {
        page.failedCursor = cursor;
        return;
      }
      page.complete = !loaded.hasMore && !isActiveRuntimeRunStatus(loaded.run.status);
      if (!loaded.events.length && page.cursors.length && cursor === page.next && loaded.nextSequence === cursor) return;
      // Legacy durable steps have an ordinal but no recorded event time.
      page.events = loaded.events.flatMap(event => normalizeAgentRuntimeTimelineEvent(event, true) || []);
      const previous = page.cursors.indexOf(cursor);
      page.cursors = previous < 0 ? [...page.cursors, cursor] : page.cursors.slice(0, previous + 1);
      page.next = loaded.nextSequence;
    } catch {
      if (!request.signal.aborted) page.failedCursor = cursor;
    } finally {
      if (pages.get(key) === page && page.request === request) {
        delete page.request;
        redraw();
      }
    }
  }
  return {
    key: JSON.stringify([scope, key]),
    get loading() { return Boolean(pages.get(key)?.request); },
    get failed() { return pages.get(key)?.failedCursor !== undefined; },
    get complete() { return pages.get(key)?.complete ?? false; },
    get hasPrevious() { return (pages.get(key)?.cursors.length || 0) > 1; },
    getVersion: () => pages.get(key)?.version ?? 0,
    subscribe: notify => {
      let observers = listeners.get(key);
      if (!observers) listeners.set(key, observers = new Set());
      observers.add(notify);
      return () => {
        observers.delete(notify);
        if (!observers.size) listeners.delete(key);
      };
    },
    project: item => {
      const page = pages.get(key);
      if (!page?.cursors.length || item.type !== "agent") return item;
      const preview = item.timeline || materializeRuntimeTimeline(item.response);
      const pageIds = new Set(page.events.map(event => event.id));
      const visible = preview.filter(event => pageIds.has(event.id) || isFinalAssistantTimelineEvent(event));
      const timeline = sortAndDedupeTimelineEvents([...page.events, ...visible]);
      const { timeline: _legacy, ...response } = item.response;
      return { ...item, response, timeline };
    },
    loadFirst: () => { if (!pages.get(key)?.cursors.length) void load(0); },
    loadMore: () => {
      const page = pages.get(key);
      if (!page?.complete || page.failedCursor !== undefined) void load(page?.failedCursor ?? page?.next ?? 0);
    },
    loadPrevious: () => {
      const cursors = pages.get(key)?.cursors;
      if (cursors && cursors.length > 1) void load(cursors[cursors.length - 2]);
    },
    release: () => {
      const page = pages.get(key);
      if (!page) return;
      pages.delete(key);
      page.request?.abort();
      redraw();
    },
  };
}

/** An explicit copy includes public speech from every page without installing those pages in the chat. */
export async function readChatDialogueForCopy(
  endpoint: string, item: Extract<ConversationItem, { type: "agent" }>, signal: AbortSignal,
) {
  const response = item.response;
  if (!response.timelineTruncated) return item;
  const session = response.sessionId || response.session_id;
  const client = response.clientTurnId || "";
  const turn = response.turnId || response.turn_id;
  const source = response.timelineSource;
  const dialogue: ChatTimelineEvent[] = [];
  let cursor = 0;
  for (;;) {
    const page = await fetchAgentRunTimeline(endpoint, session, client, cursor, signal, source, turn);
    if (!page.ok || !page.run || (!source && (page.run.turnId !== turn || page.run.sessionId !== session
      || page.run.clientTurnId !== client))) throw new Error("The requested conversation turn is unavailable.");
    for (const event of page.events) if (event.kind === "assistant") dialogue.push(event);
    if (!page.hasMore) break;
    if (!Number.isInteger(page.nextSequence) || page.nextSequence <= cursor) throw new Error("Timeline cursor did not advance.");
    cursor = page.nextSequence;
  }
  return { ...item, timeline: sortAndDedupeTimelineEvents([...dialogue, ...(item.timeline || materializeRuntimeTimeline(response))]) };
}
