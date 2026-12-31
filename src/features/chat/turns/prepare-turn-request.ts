import type { TFunction } from "i18next";
import type { ChatAttachment, ChatThread, ConversationItem } from "../../../lib/chat-types";
import { normalizeSubAgentRoute, resolveAgentMode } from "../../../lib/agent-mode";
import { goalRunTrigger } from "../../../lib/chat-relay-presentation";
import { persistAttachmentReference, resolveAttachmentPayloadReferences, resolveHistoricalAttachmentPayloads } from "../../../lib/attachment-payloads";
import { appendAttachmentSummary, buildChatHistory } from "../../../lib/conversation-utils";
import { fingerprintCompactionSource } from "../../../lib/context-compaction";
import { shouldGenerateChatTitle } from "../../../lib/chat-title";
import { withoutCancelledTurns } from "../../../lib/chat-cancellations";
import type { PreparedTurnContext, QueuedTurn, RunSingleTurnOptions } from "./turn-types";

export function plannerRouteForTurn({ agentMode, provider, providerLabel, model, thinkingLevel }: QueuedTurn) {
  return agentMode === "orchestrator" ? { provider, providerLabel, model, thinkingLevel } : undefined;
}

export function prepareTurnRequest({
  chat, chatId, turn, startedAt, background, pinnedQueueSession, prepared, options, t,
}: {
  chat?: ChatThread;
  chatId: string;
  turn: QueuedTurn;
  startedAt: number;
  background: boolean;
  pinnedQueueSession?: string;
  prepared: PreparedTurnContext | null;
  options?: Pick<RunSingleTurnOptions, "baseItems" | "sessionId" | "attachmentPayloads" | "compactedAttachmentRefs">;
  t: TFunction;
}) {
  const presentingFollowup = !background && Boolean(turn.queueId);
  const baseItems = withoutCancelledTurns(prepared?.baseItems ?? options?.baseItems ?? chat?.items ?? []).filter(
    (item) => ((item.type !== "user" && item.type !== "system_trigger") || item.clientTurnId !== turn.id)
      && !(item.type === "user" && (item.composerQueued
        || (item.queuedFrom && item.queueStatus === "delivery_unverified"))),
  );
  const shouldGenerateTitle = shouldGenerateChatTitle(chat, baseItems.length, background);
  const chatSessionId = (pinnedQueueSession ?? prepared?.sessionId ?? options?.sessionId ?? chat?.sessionId) || `session-${turn.id}`;
  const chatAgentName = chat?.agentName || "desktop-agent";
  const history = baseItems.length > 0 ? buildChatHistory(baseItems, t) : [];
  const vault = prepared?.attachmentPayloads ?? options?.attachmentPayloads ?? chat?.attachmentPayloads;
  const currentAttachments = resolveAttachmentPayloadReferences(turn.attachments, vault);
  const historicalAttachments = currentAttachments.length > 0
    ? []
    : resolveHistoricalAttachmentPayloads(
        baseItems,
        vault,
        turn.text,
        prepared?.compactedAttachmentRefs ?? options?.compactedAttachmentRefs ?? chat?.compactedAttachmentRefs,
      ).attachments;
  const requestAttachments = deduplicateRequestAttachments([...currentAttachments, ...historicalAttachments]);
  const messageForModel = appendAttachmentSummary(turn.text, requestAttachments, t);
  const summarizedSourceDigest = fingerprintCompactionSource(history);
  const summarizedSourceItemIds = new Set(
    baseItems
      .filter((item) => item.type === "user" || item.type === "system_trigger" || item.type === "question_answer" || item.type === "agent" || item.type === "compact" || item.type === "subagent")
      .map((item) => item.id),
  );
  const savedFollowupInput = presentingFollowup ? chat?.items.find(
    (item): item is Extract<ConversationItem, { type: "user" }> =>
      item.type === "user" && item.clientTurnId === turn.id,
  ) : undefined;
  // Retrying admission is still the same submission. The run receipt will
  // supply the actual start time once this input has been admitted.
  const createdAt = savedFollowupInput?.createdAt || new Date(startedAt).toISOString();
  const inputItem: Extract<ConversationItem, { type: "user" | "system_trigger" }> = turn.goalDelivery
    ? goalRunTrigger({ ...turn.goalDelivery, clientTurnId: turn.id, createdAt }, turn.text)
    : {
        ...savedFollowupInput,
        ...turn.relayAttribution,
        id: `user-${turn.id}`,
        type: "user",
        text: turn.text,
        unityCaptureRequested: turn.unityCaptureRequested,
        agentMode: resolveAgentMode(turn.agentMode, turn.planMode),
        plannerRoute: plannerRouteForTurn(turn),
        subAgentRoute: normalizeSubAgentRoute(turn.subAgentRoute),
        planMode: turn.planMode === true,
        attachments: turn.attachments,
        clientTurnId: turn.id,
        createdAt,
        ...(presentingFollowup ? {
          queuedFrom: true,
          composerQueued: true,
          queueStatus: "delivery_unverified",
          queueEnvelope: {
            agentMode: resolveAgentMode(turn.agentMode, turn.planMode),
            subAgentRoute: normalizeSubAgentRoute(turn.subAgentRoute),
            planMode: turn.planMode === true,
            provider: turn.provider,
            providerLabel: turn.providerLabel,
            model: turn.model,
            thinkingLevel: turn.thinkingLevel,
            contextLimit: turn.contextLimit,
            projectPath: turn.projectPath,
            projectType: turn.projectType,
            sessionId: chatSessionId,
            laneId: turn.queueLaneId || chatId,
            computerUseVisualTheme: turn.computerUseVisualTheme,
            computerUseVisualAccent: turn.computerUseVisualAccent,
            queueId: turn.queueId,
            sequence: turn.queueSequence,
          },
        } : {}),
      };
  const storeInputItem = (vault: NonNullable<ChatThread["attachmentPayloads"]>): ConversationItem =>
    inputItem.type === "system_trigger" ? inputItem : {
      ...inputItem,
      attachments: (inputItem.attachments || []).map((attachment) => {
        const { payloadHash, payloadKind } = persistAttachmentReference(attachment, vault);
        return { ...attachment, payloadHash, payloadKind };
      }),
    };
  return {
    chatSessionId, baseItems, shouldGenerateTitle, chatAgentName, history, requestAttachments,
    messageForModel, summarizedSourceDigest, summarizedSourceItemIds, inputItem, storeInputItem,
  };
}

function deduplicateRequestAttachments(attachments: ChatAttachment[]): ChatAttachment[] {
  const seen = new Set<string>();
  return attachments.filter((attachment) => {
    const key = attachment.payloadHash
      ? `payload:${attachment.payloadHash}`
      : `attachment:${attachment.id}`;
    if (seen.has(key)) {
      return false;
    }
    seen.add(key);
    return true;
  });
}
