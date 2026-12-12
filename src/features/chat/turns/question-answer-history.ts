import type { AgentQuestion } from "../../../lib/api";
import type { ChatThread, ConversationItem } from "../../../lib/chat-types";
import { questionContinuationOwner } from "../../../lib/runtime-scope";

type ReadChat = (chatId: string) => Promise<ChatThread | undefined>;

export function questionAnswerHistory({
  sidebarChats, readContextChat, loadChatOwner, updateChat, persistChatsNow, reportChatSaveError,
}: {
  sidebarChats: readonly Pick<ChatThread, "id" | "sessionId">[];
  readContextChat: ReadChat;
  loadChatOwner: ReadChat;
  updateChat: (id: string, change: (chat: ChatThread) => ChatThread) => void;
  persistChatsNow: (id: string) => Promise<void>;
  reportChatSaveError: (cause: unknown) => void;
}) {
  async function loadQuestionOwner(question: AgentQuestion) {
    const ownerSessionId = question.runtimeContinuation?.sessionId || question.sessionId;
    const candidates = sidebarChats.filter((chat) => chat.sessionId === ownerSessionId);
    const loaded = await Promise.all(candidates.map((chat) =>
      candidates.length > 1 ? readContextChat(chat.id) : loadChatOwner(chat.id)));
    if (loaded.some((chat) => !chat)) return undefined;
    return questionContinuationOwner(loaded.filter((chat): chat is ChatThread => Boolean(chat)), question);
  }
  const persistQuestionAnswer = (chatId: string, answerItem: Extract<ConversationItem, { type: "question_answer" }>) => {
    updateChat(chatId, (chat) => {
      const index = chat.items.findIndex((item) => item.type === "question_answer" && item.id === answerItem.id);
      if (index < 0) return { ...chat, items: [...chat.items, answerItem] };
      const items = [...chat.items];
      items[index] = answerItem;
      return { ...chat, items };
    });
    void persistChatsNow(chatId).catch(reportChatSaveError);
  };
  return { loadQuestionOwner, persistQuestionAnswer };
}
