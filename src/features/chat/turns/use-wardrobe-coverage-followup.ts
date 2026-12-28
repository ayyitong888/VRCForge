import { useCallback } from "react";
import type { ChatThread } from "../../../lib/chat-types";
import type { QueuedTurn, SubmitTurnOptions, SubmitTurnResult } from "./turn-types";
import { submitComposerTurn } from "./submit-composer-turn";

export async function submitWardrobeCoverageFollowup(input: {
  ownerChatId: string;
  owner?: Pick<ChatThread, "agentMode" | "planMode" | "subAgentRoute">;
  message: string;
  provider: string;
  providerLabel: string;
  model: string;
  thinkingLevel: string;
  submitTurn: (turn: QueuedTurn, options: SubmitTurnOptions) => Promise<SubmitTurnResult>;
  getChatById: (id: string) => ChatThread | undefined;
  reportFailure: (cause: unknown) => void;
}) {
  return submitComposerTurn({
    ownerChatId: input.ownerChatId,
    owner: input.owner,
    deliveryMode: "steer",
    message: input.message,
    attachments: [],
    provider: input.provider,
    providerLabel: input.providerLabel,
    model: input.model,
    thinkingLevel: input.thinkingLevel,
  }, {
    submitTurn: input.submitTurn,
    getChatById: input.getChatById,
    finishSubmission: () => {},
    reportFailure: input.reportFailure,
  });
}

export function useWardrobeCoverageFollowup(input: {
  activeChatId: string;
  chatAvailable: boolean;
  hasPendingQuestion: boolean;
  provider: string;
  providerLabel: string;
  model: string;
  thinkingLevel: string;
  loadChatOwner: (id: string) => Promise<ChatThread | undefined>;
  getChatById: (id: string) => ChatThread | undefined;
  submitTurn: (turn: QueuedTurn, options: SubmitTurnOptions) => Promise<SubmitTurnResult>;
  activateWorkspace: () => void;
  reportFailure: (cause: unknown, chatId: string) => void;
  reportMissingOwner: () => void;
}) {
  return useCallback(async (message: string) => {
    if (!input.activeChatId || !input.chatAvailable || input.hasPendingQuestion) return false;
    const owner = await input.loadChatOwner(input.activeChatId).catch(() => undefined);
    if (!owner) {
      input.reportMissingOwner();
      return false;
    }
    input.activateWorkspace();
    return submitWardrobeCoverageFollowup({
      ownerChatId: input.activeChatId,
      owner,
      message,
      provider: input.provider,
      providerLabel: input.providerLabel,
      model: input.model,
      thinkingLevel: input.thinkingLevel,
      submitTurn: input.submitTurn,
      getChatById: input.getChatById,
      reportFailure: cause => input.reportFailure(cause, input.activeChatId),
    });
  }, [input]);
}
