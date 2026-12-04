import { useEffect, useMemo, useRef, useState } from "react";
import { fetchChatRecord } from "../lib/api";
import { ApiError } from "../lib/api/http";
import { normalizeGoalTriggerItems } from "../lib/chat-relay-presentation";
import { isStoredChat, normalizeAgentItemTimeline } from "../lib/chat-thread";
import type { ChatThread } from "../lib/chat-types";

const PAGE_SIZE = 12;

type HistoryPage = { key: string; chat: ChatThread; nextBefore: string | null };

export function useChatHistoryPages(
  endpoint: string,
  chatId: string,
  sourceProjectPath: string | undefined,
  complete: ChatThread | null,
  updatedAt: string | undefined,
  enabled: boolean,
  sourceConfirmed: boolean,
  reportError: (cause: unknown) => void,
  revealItemId?: string,
) {
  const key = JSON.stringify([endpoint, chatId, sourceProjectPath]);
  const [page, setPage] = useState<HistoryPage | null>(null);
  const [failedKey, setFailedKey] = useState("");
  const [speculativeFailureKey, setSpeculativeFailureKey] = useState("");
  const [refreshRevision, setRefreshRevision] = useState(0);
  const observedSource = useRef({ key, sourceConfirmed, updatedAt });
  const request = useRef<AbortController | null>(null);
  const currentKey = useRef(key);
  currentKey.current = key;
  const olderPending = useRef(false);
  const onError = useRef(reportError);
  onError.current = reportError;
  const confirmed = useRef(sourceConfirmed);
  confirmed.current = sourceConfirmed;
  const retryConfirmedSource = sourceConfirmed && speculativeFailureKey === key;
  const visible = page?.key === key ? page : null;
  const hasCompleteHistory = complete !== null;

  useEffect(() => {
    const previous = observedSource.current;
    observedSource.current = { key, sourceConfirmed, updatedAt };
    // The first catalog confirmation can reuse a page from the same source.
    // Later changes refresh the active page when no complete record is loaded.
    if (!hasCompleteHistory && sourceConfirmed && previous.sourceConfirmed
      && previous.key === key && previous.updatedAt !== updatedAt) {
      setRefreshRevision((revision) => revision + 1);
    }
  }, [hasCompleteHistory, key, sourceConfirmed, updatedAt]);

  useEffect(() => {
    if (!enabled || !chatId || sourceProjectPath === undefined || hasCompleteHistory) return;
    const controller = new AbortController();
    request.current = controller;
    olderPending.current = false;
    const current = () => !controller.signal.aborted && request.current === controller && currentKey.current === key;
    void fetchChatRecord(endpoint, chatId, sourceProjectPath, { full: false, signal: controller.signal }).then((result) => {
      if (!current()) return;
      const chat = result.chats[0];
      if (!isStoredChat(chat) || chat.id !== chatId) throw new Error("Chat history is unavailable.");
      setFailedKey("");
      setPage({ key, chat: { ...chat, items: normalizeGoalTriggerItems(chat.items).map(normalizeAgentItemTimeline) }, nextBefore: result.nextBefore });
    }).catch((cause) => {
      if (!current()) return;
      if (!confirmed.current) {
        setSpeculativeFailureKey(key);
        return;
      }
      setFailedKey(key);
      onError.current(cause);
    });
    return () => controller.abort();
  }, [chatId, enabled, endpoint, hasCompleteHistory, key, refreshRevision, retryConfirmedSource, sourceProjectPath]);

  const firstVisibleId = visible?.chat.items[0]?.id;
  const firstCompleteIndex = firstVisibleId && complete
    ? complete.items.findIndex((item) => item.id === firstVisibleId)
    : -1;
  const revealIndex = revealItemId && complete ? complete.items.findIndex((item) => item.id === revealItemId) : -1;
  const completeStart = complete
    ? Math.min(firstCompleteIndex < 0 ? Math.max(0, complete.items.length - (visible?.chat.items.length || PAGE_SIZE))
      : firstCompleteIndex, revealIndex < 0 ? complete.items.length : revealIndex)
    : 0;
  const chat = useMemo(() => complete ? { ...complete, items: complete.items.slice(completeStart) } : visible?.chat ?? null,
    [complete, completeStart, visible]);

  async function loadOlder(): Promise<boolean> {
    if (!sourceConfirmed || currentKey.current !== key) return false;
    // An execution owner already contains the older rows. Keep the same
    // viewport pagination without fetching a second server snapshot.
    if (complete) {
      if (completeStart === 0) return false;
      const start = Math.max(0, completeStart - PAGE_SIZE);
      setPage({ key, chat: { ...complete, items: complete.items.slice(start) }, nextBefore: null });
      return true;
    }
    const controller = request.current;
    if (!visible?.nextBefore || !controller || controller.signal.aborted || olderPending.current
      || sourceProjectPath === undefined) return false;
    const current = () => !controller.signal.aborted && request.current === controller && currentKey.current === key;
    olderPending.current = true;
    try {
      const result = await fetchChatRecord(endpoint, chatId, sourceProjectPath, {
        before: visible.nextBefore, full: false, signal: controller.signal,
      });
      const older = result.chats[0];
      if (!current() || !isStoredChat(older) || older.id !== chatId) return false;
      setPage((previous) => previous?.key === key && previous.nextBefore === visible.nextBefore ? {
        key,
        nextBefore: result.nextBefore,
        chat: {
          ...previous.chat,
          items: normalizeGoalTriggerItems([...older.items, ...previous.chat.items]).map(normalizeAgentItemTimeline),
          attachmentPayloads: { ...older.attachmentPayloads, ...previous.chat.attachmentPayloads },
        },
      } : previous);
      return older.items.length > 0;
    } catch (cause) {
      if (current() && cause instanceof ApiError && cause.status === 409) {
        try {
          const result = await fetchChatRecord(endpoint, chatId, sourceProjectPath, { full: false, signal: controller.signal });
          const latest = result.chats[0];
          if (current() && isStoredChat(latest) && latest.id === chatId) {
            setPage({ key, chat: { ...latest, items: normalizeGoalTriggerItems(latest.items).map(normalizeAgentItemTimeline) }, nextBefore: result.nextBefore });
            return false;
          }
        } catch (refreshCause) {
          if (current()) onError.current(refreshCause);
          return false;
        }
      }
      if (current()) onError.current(cause);
      return false;
    } finally {
      if (request.current === controller) olderPending.current = false;
    }
  }

  return { chat, pending: Boolean(chatId && !chat && failedKey !== key), loadOlder, hasOlder: sourceConfirmed && (complete ? completeStart > 0 : Boolean(visible?.nextBefore)) };
}
