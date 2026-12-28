import { resolveAgentMode } from "../../../lib/agent-mode";
import { isUnstartedChat } from "../../../lib/chat-thread";
import type { ChatThread } from "../../../lib/chat-types";
import type { QueuedTurn, SubmitTurnOptions, SubmitTurnResult } from "./turn-types";

type ComposerTurn = Pick<QueuedTurn, "attachments" | "provider" | "providerLabel" | "model" | "thinkingLevel" |
  "unityCaptureRequested" | "computerUseVisualTheme" | "computerUseVisualAccent" |
  "onCompletedReply"> & {
    ownerChatId: string;
    owner?: Pick<ChatThread, "agentMode" | "planMode" | "subAgentRoute">;
    deliveryMode: "queue" | "steer";
    message: string;
  };

export async function submitComposerTurn(
  { ownerChatId, owner, deliveryMode, message, thinkingLevel, ...input }: ComposerTurn,
  { submitTurn, getChatById, finishSubmission, reportFailure }: {
    submitTurn: (turn: QueuedTurn, options: SubmitTurnOptions) => Promise<SubmitTurnResult>;
    getChatById: (id: string) => ChatThread | undefined;
    finishSubmission: (accepted: boolean, recoveredChatId?: string) => void;
    reportFailure: (cause: unknown) => void;
  },
) {
  const agentMode = resolveAgentMode(owner?.agentMode, owner?.planMode);
  const nextClientTurnId = `turn-${Date.now()}-${Math.random().toString(16).slice(2)}`;
  let accepted = false;
  try {
    const result = await submitTurn({
      ...input,
      id: nextClientTurnId,
      chatId: ownerChatId,
      agentMode,
      ...(agentMode === "orchestrator" && { thinkingLevel, subAgentRoute: owner?.subAgentRoute }),
      planMode: agentMode === "plan",
      text: message,
    }, { deliveryMode });
    accepted = result === "started" || result === "steered" || result === "queued";
  } catch (cause) {
    reportFailure(cause);
  } finally {
    const chat = getChatById(ownerChatId);
    finishSubmission(accepted, chat && !isUnstartedChat(chat) ? ownerChatId : undefined);
  }
  return accepted;
}
