import type { ChatAttachment } from "../../../lib/chat-types";
import type { QueuedTurn, SubmitTurnResult } from "./turn-types";

export function bindChatQueue(
  chatId: string,
  visible: readonly QueuedTurn[],
  { resumeQueuedTurns, cancelQueuedTurns, removeQueuedTurn, steerQueuedTurn, validateMessageAttachmentCounts }: {
    resumeQueuedTurns: (manual: boolean, chatId: string) => Promise<void>;
    cancelQueuedTurns: (chatId: string) => Promise<void>;
    removeQueuedTurn: (turnId: string, chatId: string) => Promise<boolean>;
    steerQueuedTurn: (turnId: string, chatId: string) => Promise<SubmitTurnResult>;
    validateMessageAttachmentCounts: (attachments: ChatAttachment[]) => boolean;
  },
) {
  return {
    resume: () => resumeQueuedTurns(true, chatId),
    cancel: () => cancelQueuedTurns(chatId),
    remove: (turnId: string) => removeQueuedTurn(turnId, chatId),
    async steer(turnId: string) {
      const turn = visible.find((entry) => entry.id === turnId);
      if (turn && validateMessageAttachmentCounts(turn.attachments)) return steerQueuedTurn(turnId, chatId);
    },
  };
}
