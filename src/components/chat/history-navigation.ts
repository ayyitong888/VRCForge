import type { useConversationScroll } from "../../hooks/use-conversation-scroll";
import type { ChatThread } from "../../lib/chat-types";

export function historyNavigation(
  chat: Pick<ChatThread, "id" | "forkedFromChatId" | "forkSourceTitle" | "forkPointMessageId"> | null,
  anchor: { chatId: string; messageId: string; sequence: number } | undefined,
  scroll: ReturnType<typeof useConversationScroll>,
  clearSelection?: () => void,
) {
  return {
    forkedFromChatId: chat?.forkedFromChatId,
    forkSourceTitle: chat?.forkSourceTitle,
    forkPointMessageId: chat?.forkPointMessageId,
    deepLinkAnchor: chat?.id === anchor?.chatId ? anchor : undefined,
    onBeginReading: scroll.beginReading,
    onRevealConversationItem: scroll.revealItem,
    onConversationScroll: (element: HTMLDivElement, edge?: "older" | "newer") => {
      scroll.onScroll(element, edge);
      clearSelection?.();
    },
    showScrollToBottom: !scroll.pinned,
    onScrollToBottom: scroll.scrollToBottom,
  };
}
