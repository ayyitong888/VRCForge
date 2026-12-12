import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { forkSession } from "../../lib/api/session-handoff";
import type { ChatThread } from "../../lib/chat-types";

type ChatNavigation = {
  endpoint: string;
  sidebarChats: readonly ChatThread[];
  findPersistedChat: (id: string) => Promise<ChatThread | undefined>;
  showChat: (chat: ChatThread, anchorItemId?: string) => void;
  persistChatsNow: (id: string) => Promise<void>;
  setError: (message: string) => void;
};

export function useChatNavigation({
  endpoint, sidebarChats, findPersistedChat, showChat, persistChatsNow, setError,
}: ChatNavigation) {
  const { t } = useTranslation();
  const [navigationOnlyChatId, setNavigationOnlyChatId] = useState("");
  const pendingConversationForks = useRef(new Set<string>());

  function activateWorkspace() {
    setNavigationOnlyChatId("");
  }

  function openChat(chat: ChatThread) {
    activateWorkspace();
    showChat(chat);
  }

  function openChatById(chatId: string) {
    const chat = sidebarChats.find(entry => entry.id === chatId);
    if (!chat) return false;
    openChat(chat);
    return true;
  }

  async function openPersistedChat(chatId: string, messageId?: string, viewOnly = false, mayNavigate: () => boolean = () => true) {
    const chat = await findPersistedChat(chatId);
    if (!chat || !mayNavigate()) return false;
    // A failed lookup must leave the current view and its Unity selection policy intact.
    setNavigationOnlyChatId(viewOnly ? chatId : "");
    showChat(chat, messageId);
    return true;
  }

  async function openLinkedChat(chatId: string, messageId?: string) {
    try {
      return await openPersistedChat(chatId, messageId, true);
    } catch {
      const chat = sidebarChats.find(entry => entry.id === chatId);
      if (!chat) return false;
      setNavigationOnlyChatId(chatId);
      showChat(chat);
      return true;
    }
  }

  const openCreatedConversation = async (chatId: string, navigationOnly = false, mayNavigate: () => boolean = () => true) => {
    try {
      if (await openPersistedChat(chatId, undefined, navigationOnly, mayNavigate)) return;
    } catch {
      // The creation receipt is already durable. Report only the navigation problem.
    }
    if (mayNavigate()) setError(t("chat.createdChatOpenFailed"));
  };
  const forkConversation = async (sourceChatId: string, messageId?: string, navigationOnly = false) => {
    if (!sourceChatId) return;
    const key = JSON.stringify([sourceChatId, messageId]);
    if (pendingConversationForks.current.has(key)) return;
    pendingConversationForks.current.add(key);
    try {
      await persistChatsNow(sourceChatId);
      const result = await forkSession(endpoint, { sourceChatId, messageId });
      if (result.ok && result.chatId) await openCreatedConversation(result.chatId, navigationOnly);
      else setError(t("chat.forkCreateFailed"));
    } catch {
      setError(t("chat.forkCreateFailed"));
    } finally {
      pendingConversationForks.current.delete(key);
    }
  };

  return {
    openChat, openChatById, openPersistedChat, openLinkedChat, openCreatedConversation, forkConversation,
    navigationOnlyChatId, activateWorkspace, markLinkedDraft: setNavigationOnlyChatId,
  };
}
