import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { TEMP_CHATS_COLLAPSE_KEY, type ActiveView } from "../lib/app-view";
import { sortChatsByPin } from "../lib/chat-thread";
import type { ChatThread, ProjectType } from "../lib/chat-types";
import { latestChatReplyMarker } from "../lib/chat-unread";
import { normalizeProjectPathKey } from "../lib/project-path";

import { useChatReading } from "../features/chat/history/use-chat-reading";
import { useChatStorage } from "../features/chat/history/use-chat-storage";
import { useChatMenu, useSessionSidebar } from "../features/chat/sidebar/use-session-sidebar";

type InitialChatState = {
  chats: ChatThread[];
  activeChatId: string;
};

type UseChatSessionsParams = {
  activeView: ActiveView;
  chatContentVisible?: boolean;
  endpoint: string;
  runtimeConnected: boolean;
  projectPrefsReady: boolean;
  projectPaths: string[];
  customProjectPaths: string[];
  activeProjectPath: string;
  activeProjectType?: ProjectType;
  setActiveProjectType?: (value: ProjectType) => void;
  setActiveProjectPath: (value: string) => void;
  setActiveView: (value: ActiveView) => void;
  setError: (message: string) => void;
  expandProjectGroup: (projectPath: string) => void;
  initialChatState: InitialChatState;
};

export function useChatSessions({
  activeView,
  chatContentVisible = true,
  endpoint,
  runtimeConnected,
  projectPrefsReady,
  projectPaths,
  customProjectPaths,
  activeProjectPath,
  activeProjectType = "general",
  setActiveProjectType,
  setActiveProjectPath,
  setActiveView,
  setError,
  expandProjectGroup,
  initialChatState,
}: UseChatSessionsParams) {
  const { i18n } = useTranslation();
  const [activeChatId, setActiveChatId] = useState(() => initialChatState.activeChatId);
  const selectedConversationRef = useRef({ activeChatId, activeProjectPath });
  selectedConversationRef.current = { activeChatId, activeProjectPath };
  // A child panel or modal covers the transcript without leaving its workspace.
  const visibleId = activeView === "chat" ? activeChatId : "";
  const pageRef = useRef<Pick<ReturnType<typeof useChatReading>, "page" | "forget">>();
  const menu = useChatMenu((id, title) => {
    void loadChatOwner(id).then(() => updateChat(id, chat => ({ ...chat, title, titleSource: "manual" }))).catch(reportChatSaveError);
  });
  const { setChatMenu, setDeleteTargetId } = menu;
  const {
    ownerVersion, catalog, sidebarCacheEntries, deleted, chatStorageLoadSucceeded, activeOrder,
    makeDraftChat, setProjectArchived, chats, activeChat, loadChatOwner, updateChat, getChatById, reportChatSaveError, ...storage
  } = useChatStorage({
    endpoint, runtimeConnected, projectPrefsReady, projectPaths, customProjectPaths, activeProjectPath,
    initialChats: initialChatState.chats, visibleId, activeChatId, setError,
    readDisplayedPage: () => pageRef.current?.page,
    forgetPage: id => pageRef.current?.forget(id),
    onConflictCopies: ids => setActiveChatId(current => ids.get(current) || current),
    onDelete(id) {
      setActiveChatId(current => current === id ? "" : current);
      setDeleteTargetId("");
      setChatMenu(null);
    },
    onRecycle(keys, ids) {
      const selected = selectedConversationRef.current;
      if (keys.has(normalizeProjectPathKey(selected.activeProjectPath)) || ids.has(selected.activeChatId)) {
        newConversation("", "general");
      }
    },
  });
  const { setHistoryAnchor, page, forget, ...reading } = useChatReading(
    endpoint, activeView, activeChatId, activeChat, catalog, sidebarCacheEntries, activeOrder,
    runtimeConnected, projectPrefsReady, chatStorageLoadSucceeded, setError,
  );
  pageRef.current = { page, forget };
  const { sidebarChats, chatSidebar } = useSessionSidebar(
    chats, ownerVersion, catalog, sidebarCacheEntries, deleted, activeChatId, activeView, i18n.language,
  );
  const sidebarRef = useRef(sidebarChats);
  sidebarRef.current = sidebarChats;
  const viewedChatId = activeChat?.id;
  useEffect(() => {
    if (activeView !== "chat" || !chatContentVisible || !viewedChatId) return;
    const markViewed = () => {
      if (document.visibilityState !== "visible" || !document.hasFocus()) return;
      const chat = getChatById(viewedChatId);
      const marker = chat && latestChatReplyMarker(chat);
      if (chat && marker && chat.lastViewedAt !== marker) {
        updateChat(chat.id, (current) => ({ ...current, lastViewedAt: marker }));
      }
    };
    markViewed();
    window.addEventListener("focus", markViewed);
    document.addEventListener("visibilitychange", markViewed);
    return () => {
      window.removeEventListener("focus", markViewed);
      document.removeEventListener("visibilitychange", markViewed);
    };
  }, [activeView, viewedChatId, activeChat, chatContentVisible]);

  function createLinkedDraft(projectPath: string, projectType: ProjectType) {
    const draft = makeDraftChat(`chat-${crypto.randomUUID()}`, projectPath, projectType);
    openChat(draft);
    return draft.id;
  }

  function ensureActiveChat(): string {
    const existing = getChatById(activeChatId);
    if (existing) return existing.id;
    const draft = makeDraftChat(`chat-${Date.now()}`, activeProjectPath, activeProjectType || (activeProjectPath ? "unity" : "general"), true);
    setActiveChatId(draft.id);
    return draft.id;
  }

  function newConversation(projectPath?: string, projectType: ProjectType = projectPath ? "unity" : activeProjectType) {
    setActiveView("chat");
    if (projectPath !== undefined) {
      setActiveProjectPath(projectPath);
    }
    setActiveProjectType?.(projectType);
    setActiveChatId("");
    setError("");
  }

  function togglePinChat(chatId: string) {
    void loadChatOwner(chatId).then(() => updateChat(chatId, (chat) => ({ ...chat, pinned: !chat.pinned }))).catch(reportChatSaveError);
  }

  function toggleTestChat(chatId: string) {
    void loadChatOwner(chatId).then(() => updateChat(chatId, (chat) => ({ ...chat, isTestChat: !chat.isTestChat }))).catch(reportChatSaveError);
  }

  function bindProject(projectPath: string, projectType: ProjectType = "unity") {
    setActiveProjectPath(projectPath);
    setActiveProjectType?.(projectType);
    if (activeChatId) {
      void loadChatOwner(activeChatId).then(() => updateChat(activeChatId, (chat) => ({ ...chat, projectPath, projectType }))).catch(reportChatSaveError);
    }
  }

  function newTemporaryChat() {
    setActiveView("chat");
    setActiveProjectPath("");
    setActiveProjectType?.("general");
    setError("");
    expandProjectGroup(TEMP_CHATS_COLLAPSE_KEY);
    setActiveChatId("");
  }

  async function archiveProjectChats(path: string, archived: boolean) {
    const key = normalizeProjectPathKey(path);
    if (!key) {
      return;
    }
    const ids = sidebarRef.current.filter(chat => normalizeProjectPathKey(chat.projectPath) === key).map(chat => chat.id);
    try {
      await setProjectArchived(key, ids, archived);
    } catch (cause) {
      reportChatSaveError(cause);
      return;
    }
    if (archived && activeProjectPath && normalizeProjectPathKey(activeProjectPath) === key) {
      setActiveChatId("");
    }
  }

  function openChat(chat: ChatThread, anchorItemId?: string) {
    setHistoryAnchor(anchorItemId ? { chatId: chat.id, itemId: anchorItemId } : undefined);
    setActiveView("chat");
    setActiveChatId(chat.id);
    setActiveProjectPath(chat.projectPath);
    setActiveProjectType?.(chat.projectType || (chat.projectPath ? "unity" : "general"));
    setChatMenu(null);
  }

  function selectProject(projectPath: string, projectType: ProjectType = "unity") {
    setActiveView("chat");
    setActiveProjectPath(projectPath);
    setActiveProjectType?.(projectType);
    const latest = sortChatsByPin(sidebarRef.current.filter((chat) => (
      normalizeProjectPathKey(chat.projectPath) === normalizeProjectPathKey(projectPath) && !chat.archived
    )))[0];
    setActiveChatId(latest ? latest.id : "");
  }

  return {
    ...storage, ...reading, ...menu,
    chats, activeChat, activeChatId, setActiveChatId, chatSidebar, sidebarChats,
    loadChatOwner, getChatById, updateChat, reportChatSaveError,
    ensureActiveChat, newConversation, togglePinChat, toggleTestChat, bindProject,
    newTemporaryChat, archiveProjectChats, openChat, createLinkedDraft, selectProject,
  };
}
