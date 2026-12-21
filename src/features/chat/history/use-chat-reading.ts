import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { useChatHistoryPages } from "../../../hooks/use-chat-history-pages";
import { useChatHistoryTimeline } from "../../../hooks/use-chat-history-timeline";
import { type ChatCatalogEntry } from "../../../lib/api";
import { type ActiveView } from "../../../lib/app-view";
import { type ChatSidebarCacheEntry } from "../../../lib/chat-sidebar-cache";
import type { ChatThread } from "../../../lib/chat-types";

export function useChatReading(
  endpoint: string, activeView: ActiveView, activeChatId: string, activeChat: ChatThread | null,
  catalog: readonly ChatCatalogEntry[] | null, sidebarCacheEntries: readonly ChatSidebarCacheEntry[],
  activeOrder: string[] | undefined, runtimeConnected: boolean, projectPrefsReady: boolean,
  chatStorageLoadSucceeded: boolean, setError: (message: string) => void,
) {
  const { t } = useTranslation();
  const [historyAnchor, setHistoryAnchor] = useState<{ chatId: string; itemId: string }>();
  useEffect(() => {
    if (historyAnchor && (activeView !== "chat" || historyAnchor.chatId !== activeChatId)) setHistoryAnchor(undefined);
  }, [activeChatId, activeView, historyAnchor]);
  const selectedEntry = catalog?.find((entry) => entry.id === activeChatId);
  const cachedEntry = catalog === null && !activeChat
    ? sidebarCacheEntries.find((entry) => entry.id === activeChatId)
    : undefined;
  const cachedSource = cachedEntry?.sourceProjectPath;
  const usingCachedSource = cachedSource !== undefined;
  const history = useChatHistoryPages(
    endpoint, activeView === "chat" ? activeChatId : "", selectedEntry?.sourceProjectPath ?? cachedSource, activeView === "chat" ? activeChat : null,
    selectedEntry?.updatedAt,
    runtimeConnected && projectPrefsReady, !usingCachedSource, () => setError(t("chat.sessionRestoreFailed")),
    historyAnchor?.chatId === activeChatId ? historyAnchor.itemId : undefined,
    activeOrder,
  );
  const { chat: historyWithTimeline, timelinePageFor: historyTimelinePageFor } = useChatHistoryTimeline(
    endpoint, runtimeConnected && !usingCachedSource, history.chat,
  );
  const displayChat = usingCachedSource ? null : historyWithTimeline;
  const previewChat = usingCachedSource ? history.chat : null;
  const activeChatPending = usingCachedSource || (history.pending && (!chatStorageLoadSucceeded || Boolean(selectedEntry)));

  return {
    setHistoryAnchor, page: history.chat, forget: history.forget,
    cancelPendingChatAnchor: historyAnchor && history.pending ? () => setHistoryAnchor(undefined) : undefined,
    selectedChatTitle: activeChat?.title ?? selectedEntry?.title ?? cachedEntry?.title ?? history.chat?.title,
    displayChat,
    historyTimelinePageFor,
    activeChatPending,
    previewChat,
    loadOlderChatMessages: history.loadOlder,
    loadNewerChatMessages: history.loadNewer,
    chatHistoryPageCommit: history.pageCommit,
    hasNewerChatMessages: history.hasNewer,
    visibleActionIds: history.visibleActionIds,
    loadLatestChatMessages: history.loadLatest,
    rememberChatReadingAnchor: history.rememberAnchor,
    loadChatNavigationTurn: history.loadAround, previewChatNavigationTurn: history.previewAround, chatNavigationTurns: history.navigationTurns,
    hasOlderChatMessages: history.hasOlder,
  };
}
