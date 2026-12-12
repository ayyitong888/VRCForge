import type { TFunction } from "i18next";
import type { ProviderModelInfo } from "../../../lib/api";
import type { ChatThread } from "../../../lib/chat-types";
import { buildChatContextUsage, latestAgentContextUsage } from "../../../lib/conversation-utils";

/** Read the same owner as the compaction card, independent of the history viewport. */
export function composerContextUsage(
  items: ChatThread["items"] = [],
  chat: Pick<ChatThread, "compaction" | "contextUsageCache"> | null,
  provider: string, model: string, modelInfo: ProviderModelInfo | undefined, t: TFunction, contextWindow?: number,
) {
  let stream;
  for (let index = items.length - 1; index >= 0; index--) {
    const item = items[index];
    if (item.type === "streaming" && !item.forkInherited) {
      stream = item;
      break;
    }
  }
  const live = stream?.contextUsage;
  const usage = buildChatContextUsage(
    live ?? latestAgentContextUsage(items), chat, live?.provider || provider, live?.model || model, modelInfo, t, contextWindow,
  );
  return stream && !live && usage?.source === "provider_usage" ? { ...usage, previousTurn: true } : usage;
}
