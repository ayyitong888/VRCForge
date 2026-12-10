import type { ChatThread, ConversationItem } from "./chat-types";
import { releasedReply } from "./chat-types";

type AgentItem = Extract<ConversationItem, { type: "agent" }>;

export function runtimeReplyItemId(clientTurnId: string): string {
  return `runtime-reply-${clientTurnId}`;
}

export function chatHasViewedReply(chat: ChatThread, replyId: string): boolean {
  const marker = chat.lastViewedAt;
  if (!marker) return false;
  if (marker === replyId) return true;
  const replyIndex = chat.items.findIndex(item => item.id === replyId);
  if (replyIndex < 0) return false;
  const markerIndex = chat.items.findIndex(item => item.id === marker);
  if (markerIndex >= 0) return markerIndex >= replyIndex;
  // Older saves used the reply's timestamp as a marker. Resolve only the
  // exact saved receipt before comparing its position in the message order.
  const legacyIndex = chat.items.findIndex(item => item.type === "agent"
    && (item.completedAt || item.response.completedAt || item.createdAt) === marker);
  return legacyIndex >= replyIndex;
}

function isChatReply(item: ConversationItem): item is AgentItem {
  if (item.type !== "agent") return false;
  const { plan, status } = item.response;
  return Boolean(plan?.reply?.trim() || plan?.publicMessages?.some((message) => message.text.trim())
    || status === "completed" || plan?.nextStep === "done" || plan?.nextStep === "completed");
}

export function latestChatReplyMarker(chat: ChatThread): string | undefined {
  for (let index = chat.items.length - 1; index >= 0; index--) {
    const item = chat.items[index];
    if (isChatReply(item)) return item.id;
  }
  return chat[releasedReply]?.marker;
}
