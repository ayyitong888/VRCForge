import { useEffect, useMemo, useRef, useState } from "react";
import { fetchAgentRunTimeline } from "../lib/api/agent-runtime";
import type { ChatThread, ChatTimelineEvent, ConversationItem } from "../lib/chat-types";
import { isActiveRuntimeRunStatus } from "../lib/runtime-run-status";
import { mergeTruncatedRuntimeTimeline } from "./use-runtime-turn-activity";

type TimelineBackfill = {
  events: ChatTimelineEvent[];
  nextSequence: number;
  complete: boolean;
  loading: boolean;
  failed: boolean;
};

export type HistoryTimelinePage = {
  loading: boolean;
  failed: boolean;
  loadFirst: () => void;
  loadMore: () => void;
};

function receiptOwner(item: ConversationItem, sessionId: string) {
  if (item.type !== "agent" || item.forkInherited || item.response.timelineTruncated !== true) return;
  const response = item.response;
  const ownerSession = response.sessionId || response.session_id;
  const clientTurnId = response.clientTurnId;
  const turnId = response.turnId || response.turn_id;
  if (!sessionId || ownerSession !== sessionId || !clientTurnId || !turnId) return;
  return { clientTurnId, turnId, key: JSON.stringify([item.id, ownerSession, clientTurnId, turnId]) };
}

/** Project only the event pages requested for an exact historical invocation. */
export function useChatHistoryTimeline(
  endpoint: string, connected: boolean, chat: ChatThread | null,
) {
  const sessionId = chat?.sessionId || "";
  const scope = JSON.stringify([endpoint, chat?.id, chat?.projectPath, sessionId]);
  const currentScope = useRef(scope);
  currentScope.current = connected ? scope : "";
  const attempts = useRef(new Map<string, AbortController>());
  const [projection, setProjection] = useState<{ scope: string; items: Map<string, TimelineBackfill> }>();

  useEffect(() => () => {
    for (const controller of attempts.current.values()) controller.abort();
    attempts.current.clear();
  }, [scope, connected]);

  function timelinePageFor(item: ConversationItem): HistoryTimelinePage | undefined {
    const identity = receiptOwner(item, sessionId);
    if (!connected || !identity) return;
    const { key, clientTurnId, turnId } = identity;
    const page = projection?.scope === scope ? projection.items.get(key) : undefined;
    if (page?.complete) return;
    const previous = page || { events: [], nextSequence: 0, complete: false, loading: false, failed: false };

    const update = (backfill: TimelineBackfill) => setProjection(saved => {
      const items = new Map(saved?.scope === scope ? saved.items : undefined);
      items.set(key, backfill);
      return { scope, items };
    });
    const loadMore = () => {
      if (attempts.current.has(key) || currentScope.current !== scope) return;
      const controller = new AbortController();
      attempts.current.set(key, controller);
      const { signal } = controller;
      update({ ...previous, loading: true, failed: false });
      void (async () => {
        let result: TimelineBackfill = { ...previous, loading: false, failed: true };
        try {
          const next = previous.nextSequence;
          const loaded = await fetchAgentRunTimeline(endpoint, sessionId, clientTurnId, next, signal);
          if (loaded.ok && loaded.run?.sessionId === sessionId && loaded.run.clientTurnId === clientTurnId
            && loaded.run.turnId === turnId && Number.isInteger(loaded.nextSequence)
            && (loaded.hasMore ? loaded.nextSequence > next : loaded.nextSequence >= next)) {
            result = {
              events: [...previous.events, ...loaded.events],
              nextSequence: loaded.nextSequence,
              complete: !loaded.hasMore && !isActiveRuntimeRunStatus(loaded.run.status),
              loading: false,
              failed: false,
            };
          }
        } catch {
          // Keep the available receipt readable and retry this cursor on demand.
        } finally {
          if (attempts.current.get(key) === controller) attempts.current.delete(key);
          if (!signal.aborted && currentScope.current === scope) update(result);
        }
      })();
    };
    return {
      loading: previous.loading && attempts.current.has(key),
      failed: previous.failed,
      loadFirst: () => { if (previous.nextSequence === 0) loadMore(); },
      loadMore,
    };
  }

  const projectedChat = useMemo(() => {
    if (!chat || projection?.scope !== scope) return chat;
    return { ...chat, items: chat.items.map(item => {
      const identity = receiptOwner(item, sessionId);
      if (!identity || item.type !== "agent") return item;
      const recovered = projection.items.get(identity.key);
      return recovered && (recovered.events.length || recovered.complete)
        ? mergeTruncatedRuntimeTimeline(item, recovered.events, recovered.complete) : item;
    }) };
  }, [chat, projection, scope, sessionId]);
  return { chat: projectedChat, timelinePageFor };
}
