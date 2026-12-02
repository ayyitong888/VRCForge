import { useEffect, useMemo, useRef, useState } from "react";
import { fetchAgentRunTimeline } from "../lib/api/agent-runtime";
import type { ChatThread, ChatTimelineEvent, ConversationItem } from "../lib/chat-types";
import { isActiveRuntimeRunStatus } from "../lib/runtime-run-status";
import { mergeTruncatedRuntimeTimeline } from "./use-runtime-turn-activity";

type TimelineBackfill = { events: ChatTimelineEvent[]; complete: boolean };

function receiptOwner(item: ConversationItem, sessionId: string) {
  if (item.type !== "agent" || item.forkInherited || item.response.timelineTruncated !== true) return;
  const response = item.response;
  const ownerSession = response.sessionId || response.session_id;
  const clientTurnId = response.clientTurnId;
  const turnId = response.turnId || response.turn_id;
  if (!sessionId || ownerSession !== sessionId || !clientTurnId || !turnId) return;
  return { clientTurnId, turnId, key: JSON.stringify([item.id, ownerSession, clientTurnId, turnId]) };
}

/** Fill a visible, read-only history page from the exact durable invocation. */
export function useChatHistoryTimeline(
  endpoint: string, connected: boolean, chat: ChatThread | null,
): ChatThread | null {
  const sessionId = chat?.sessionId || "";
  const scope = JSON.stringify([endpoint, chat?.id, chat?.projectPath, sessionId]);
  const currentScope = useRef(scope);
  currentScope.current = scope;
  const attempts = useRef(new Map<string, AbortController>());
  const [projection, setProjection] = useState<{ scope: string; items: Map<string, TimelineBackfill> }>();

  useEffect(() => () => {
    for (const controller of attempts.current.values()) controller.abort();
    attempts.current.clear();
  }, [scope, connected]);

  useEffect(() => {
    if (!connected || !chat) return;
    for (const item of chat.items) {
      const identity = receiptOwner(item, sessionId);
      if (!identity || attempts.current.has(identity.key)) continue;
      const controller = new AbortController();
      attempts.current.set(identity.key, controller);
      const { signal } = controller;
      void (async () => {
        const events: ChatTimelineEvent[] = [];
        let next = 0;
        let complete = false;
        while (!signal.aborted && currentScope.current === scope) {
          const page = await fetchAgentRunTimeline(endpoint, sessionId, identity.clientTurnId, next, signal);
          if (signal.aborted || currentScope.current !== scope || !page.ok
            || page.run?.sessionId !== sessionId || page.run.clientTurnId !== identity.clientTurnId
            || page.run.turnId !== identity.turnId
            || !Number.isInteger(page.nextSequence) || page.nextSequence < next
            || (page.hasMore && page.nextSequence === next)) return;
          events.push(...page.events);
          next = page.nextSequence;
          if (!page.hasMore) {
            complete = !isActiveRuntimeRunStatus(page.run.status);
            break;
          }
        }
        if (signal.aborted || currentScope.current !== scope || !events.length) return;
        setProjection(previous => {
          const items = new Map(previous?.scope === scope ? previous.items : undefined);
          items.set(identity.key, { events, complete });
          return { scope, items };
        });
      })().catch(() => {
        // Reading a truncated receipt remains possible when its ledger
        // is temporarily unavailable. Reopening the history retries it.
      });
    }
  }, [chat, connected, endpoint, scope, sessionId]);

  return useMemo(() => {
    if (!chat || projection?.scope !== scope) return chat;
    return { ...chat, items: chat.items.map(item => {
      const identity = receiptOwner(item, sessionId);
      if (!identity || item.type !== "agent") return item;
      const recovered = projection.items.get(identity.key);
      return recovered ? mergeTruncatedRuntimeTimeline(item, recovered.events, recovered.complete) : item;
    }) };
  }, [chat, projection, scope, sessionId]);
}
