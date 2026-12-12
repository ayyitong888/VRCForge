import { useEffect, useRef, useState } from "react";
import { type ChatCatalogEntry } from "../../../lib/api";
import { type ActiveView } from "../../../lib/app-view";
import { saveChatSidebarCache, type ChatSidebarCacheEntry } from "../../../lib/chat-sidebar-cache";
import { formatChatSidebarTime, groupSidebarChats } from "../../../lib/chat-thread";
import type { ChatThread } from "../../../lib/chat-types";
import { normalizeProjectPathKey } from "../../../lib/project-path";
import { chatSidebarActivity, type SidebarChatActivity } from "../../../lib/sidebar-view";

// Keep sidebar render snapshots outside the save/retry callbacks' closure.
export function useSessionSidebar(
  chats: readonly ChatThread[], version: number, catalog: ChatCatalogEntry[] | null, fallback: ChatSidebarCacheEntry[],
  deleted: ReadonlySet<string>, activeChatId: string, activeView: ActiveView, language: string,
) {
  const activityCache = useRef(new WeakMap<ChatThread, SidebarChatActivity | null>());
  type SidebarSnapshot = { sidebarChats: ChatThread[]; chatSidebar: ReturnType<typeof groupSidebarChats> & {
    times: Map<string, string>; activityByChat: Map<string, SidebarChatActivity> } };
  // React memo dependencies and effect cleanup frames otherwise own a second
  // body array after navigation. This slot holds only the current projection.
  const current = useRef<(SidebarSnapshot & { version: number; catalog: typeof catalog; fallback: typeof fallback;
    language: string; activeChatId: string; activeView: ActiveView })>();
  const previous = current.current;
  if (!previous || previous.version !== version || previous.catalog !== catalog || previous.fallback !== fallback
    || previous.language !== language || previous.activeChatId !== activeChatId || previous.activeView !== activeView) {
    const loaded = new Set(chats.map(chat => chat.id));
    const sidebarChats = [...chats, ...(catalog ?? fallback).filter(row => !loaded.has(row.id) && !deleted.has(row.id))
      .map(row => ({ ...row, items: [] }))];
    const now = Date.now();
    const times = new Map<string, string>();
    const activityByChat = new Map<string, SidebarChatActivity>();
    for (const chat of sidebarChats) {
      times.set(chat.id, formatChatSidebarTime(chat, now, language));
      if (!activityCache.current.has(chat)) activityCache.current.set(chat, chatSidebarActivity(chat) || null);
      const activity = activityCache.current.get(chat);
      if (activity && !(activity === "completed" && activeView === "chat" && chat.id === activeChatId)) activityByChat.set(chat.id, activity);
    }
    current.current = { version, catalog, fallback, language, activeChatId, activeView, sidebarChats,
      chatSidebar: { ...groupSidebarChats(sidebarChats, normalizeProjectPathKey), times, activityByChat } };
  }
  useEffect(() => {
    if (catalog) saveChatSidebarCache(current.current!.sidebarChats, catalog);
  }, [version, catalog, fallback]);
  return current.current!;
}

export function useChatMenu(rename: (id: string, title: string) => void) {
  const [chatMenu, setChatMenu] = useState<{ chatId: string; x: number; y: number } | null>(null);
  const [renamingChatId, setRenamingChatId] = useState("");
  const [renameDraft, setRenameDraft] = useState("");
  const [deleteTargetId, setDeleteTargetId] = useState("");
  function startRenameChat(chat: ChatThread) {
    setRenamingChatId(chat.id);
    setRenameDraft(chat.title || "");
  }

  function commitRenameChat(cancel = false) {
    if (!cancel && renamingChatId) {
      const title = renameDraft.trim();
      if (title) rename(renamingChatId, title);
    }
    setRenamingChatId("");
    setRenameDraft("");
  }

  return { chatMenu, setChatMenu, renamingChatId, renameDraft, setRenameDraft,
    deleteTargetId, setDeleteTargetId, startRenameChat, commitRenameChat };
}
