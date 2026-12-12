import { useCallback, useMemo, useRef, useState } from "react";
import type { ChatThread } from "../lib/chat-types";
import { actOnSessionHandoff, replyToSessionHandoff } from "../lib/api/session-handoff";
import { normalizeProjectPathKey, shortPath } from "../lib/project-path";

type SessionHandoffOwner = {
  activeChatId: string;
  closeSend: () => void;
  displayChat?: Pick<ChatThread, "items" | "projectPath">;
  getChatById: (chatId: string) => ChatThread | undefined;
  loadChatOwner: (chatId: string) => Promise<unknown>;
  readReleasedChatItems: (chatId: string, itemIds: string[]) => Promise<ChatThread["items"]>;
  reportChatSaveError: (cause: unknown) => void;
  sidebarChats: readonly Pick<ChatThread, "id" | "projectPath" | "title">[];
  titleFallback: string;
  projectItems: readonly { path?: string; name?: string }[];
  persistChatsNow: (chatId: string) => Promise<void>;
  openCreatedConversation: (chatId: string, navigationOnly?: boolean, mayNavigate?: () => boolean) => Promise<void>;
  updateChat: (chatId: string, update: (chat: ChatThread) => ChatThread) => void;
};

export function useSessionHandoff(endpoint: string, owner: SessionHandoffOwner) {
  const [busyId, setBusyId] = useState("");
  const currentSourceChatId = useRef(owner.activeChatId);
  currentSourceChatId.current = owner.activeChatId;
  const targetChats = useMemo(() => {
    const sourceScope = normalizeProjectPathKey(owner.displayChat?.projectPath ?? owner.getChatById(owner.activeChatId)?.projectPath ?? "");
    return owner.sidebarChats
      .filter((chat) => chat.id !== owner.activeChatId && normalizeProjectPathKey(chat.projectPath || "") === sourceScope)
      .map((chat) => ({ id: chat.id, title: chat.title || owner.titleFallback }));
  }, [owner.activeChatId, owner.displayChat, owner.getChatById, owner.sidebarChats, owner.titleFallback]);
  const targetProjects = useMemo(() => owner.projectItems.flatMap((project) => project.path
    ? [{ path: project.path, title: project.name || shortPath(project.path) }] : []), [owner.projectItems]);
  const updateCardStatus = useCallback(async (chatId: string, cardItemId: string, handoffId: string, status: string) => {
    const loaded = await owner.loadChatOwner(chatId).catch((cause) => {
      owner.reportChatSaveError(cause);
      return undefined;
    });
    if (!loaded) return;
    const released = await owner.readReleasedChatItems(chatId, [cardItemId]).catch((cause) => {
      owner.reportChatSaveError(cause);
      return [];
    });
    owner.updateChat(chatId, (chat) => {
      const card = chat.items.find((item) => item.id === cardItemId) ?? released[0];
      if (card?.type !== "handoff_card" || card.handoffId !== handoffId || card.status === status) return chat;
      const updated = { ...card, status };
      const items = chat.items.includes(card)
        ? chat.items.map((item) => item === card ? updated : item)
        : [...chat.items, updated];
      return { ...chat, items };
    });
  }, [owner]);

  const act = useCallback(async (handoffId: string, action: "accept" | "dismiss" | "cancel" | "pause" | "resume") => {
    const sourceChatId = owner.activeChatId;
    const sourceCardItemId = owner.displayChat?.items.find(
      (item) => item.type === "handoff_card" && item.handoffId === handoffId,
    )?.id;
    setBusyId(handoffId);
    try {
      const result = await actOnSessionHandoff(endpoint, handoffId, action);
      const status = action === "accept" ? "materialized" : action === "dismiss" ? "dismissed"
        : action === "pause" ? "paused" : action === "resume" ? "pending_review" : undefined;
      if (status && sourceChatId && sourceCardItemId) {
        await updateCardStatus(sourceChatId, sourceCardItemId, handoffId, status);
      }
      return result;
    } finally {
      setBusyId((current) => current === handoffId ? "" : current);
    }
  }, [endpoint, owner.activeChatId, owner.displayChat, updateCardStatus]);

  const reply = useCallback((handoffId: string, text: string) => {
    const card = owner.displayChat?.items.find(
      (item) => item.type === "handoff_card" && item.handoffId === handoffId,
    );
    if (!card || card.type !== "handoff_card" || !card.sourceChatId || !card.targetChatId) return;
    return replyToSessionHandoff(endpoint, card.targetChatId, card.sourceChatId, handoffId, text);
  }, [endpoint, owner.displayChat]);

  const onCreated = useCallback((chatId: string, sourceChatId: string) => {
    const stillAtSource = () => currentSourceChatId.current === sourceChatId;
    if (stillAtSource()) owner.closeSend();
    void owner.openCreatedConversation(chatId, false, stillAtSource);
  }, [owner.closeSend, owner.openCreatedConversation]);

  return {
    busyId,
    targetChats,
    targetProjects,
    beforeSend: owner.persistChatsNow,
    onCreated,
    accept: (id: string) => act(id, "accept"),
    dismiss: (id: string) => act(id, "dismiss"),
    cancel: (id: string) => act(id, "cancel"),
    pause: (id: string) => act(id, "pause"),
    resume: (id: string) => act(id, "resume"),
    reply,
  };
}
