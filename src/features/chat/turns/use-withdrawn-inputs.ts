import { useLayoutEffect } from "react";
import type { useComposerDraft } from "../../../hooks/use-composer-draft";
import { resolveAttachmentPayloadReferences } from "../../../lib/attachment-payloads";
import { withoutCancelledTurns } from "../../../lib/chat-cancellations";
import { forgetLocalChatInputs } from "../../../lib/chat-local-inputs";
import { agentRelaySource } from "../../../lib/chat-relay-presentation";
import type { ChatThread, ConversationItem } from "../../../lib/chat-types";
import { followsChatSession } from "./turn-ownership";

/** The transcript owns receipts. Only unconsumed input returns to the composer. */
export function useWithdrawnInputs(
  chats: ChatThread[], endpoint: string, returnDraft: ReturnType<typeof useComposerDraft>["returnQueuedDraft"],
  updateChat: (id: string, change: (chat: ChatThread) => ChatThread) => void, reportFailure: (error: unknown) => void,
) {
  useLayoutEffect(() => {
    for (const chat of chats) {
      const kept = withoutCancelledTurns(chat.items);
      if (kept === chat.items) continue;
      const retained = new Set(kept);
      const withdrawn = chat.items.filter((item): item is Extract<ConversationItem, { type: "user" }> =>
        item.type === "user" && !retained.has(item));
      withdrawn.sort((a, b) => (a.queueEnvelope?.sequence ?? Infinity) - (b.queueEnvelope?.sequence ?? Infinity));
      for (const item of withdrawn) {
        if (!item.composerQueued || item.queueStatus !== "cancelled" || !item.clientTurnId || item.forkInherited
          || agentRelaySource(item) !== undefined || !followsChatSession(chat, item.queueEnvelope?.sessionId)) continue;
        returnDraft(chat.id, {
          id: item.clientTurnId, text: item.text, unityCaptureRequested: item.unityCaptureRequested,
          attachments: resolveAttachmentPayloadReferences(item.attachments || [], chat.attachmentPayloads),
        });
      }
      const ids = new Set(withdrawn.flatMap(item => item.clientTurnId ? [item.clientTurnId] : []));
      if (ids.size) void forgetLocalChatInputs(endpoint, chat, ids).catch(reportFailure);
      updateChat(chat.id, current => {
        const items = current.items === chat.items ? kept : withoutCancelledTurns(current.items);
        return items === current.items ? current : { ...current, items };
      });
    }
  }, [chats, endpoint]);
}
