import type { AgentRuntimeFollowup } from "../../../lib/api/agent-runtime";
import { resolveAttachmentPayloadReferences } from "../../../lib/attachment-payloads";
import { steerConsumptionOwner, type ChatAttachment, type ChatThread, type ConversationItem } from "../../../lib/chat-types";
import { normalizeSubAgentRoute, resolveAgentMode } from "../../../lib/agent-mode";
import { isAgentRelayInput, isRelayReplay, relayAttribution } from "../../../lib/chat-relay-presentation";
import { followsChatSession } from "./turn-ownership";
import type { QueuedTurn } from "./turn-types";

/** A live or persisted receipt beats a late admission response or stale queue snapshot. */
export function recordedSteerOutcome(chat: ChatThread | undefined, inputId: string, target?: string) {
  if (!chat || !target) return;
  for (const item of chat.items) {
    if (item.forkInherited) continue;
    if (item.type === "user" && item.clientTurnId === inputId) {
      const owner = item[steerConsumptionOwner];
      if (owner && owner.sessionId === chat.sessionId && owner.clientTurnId === target) return "steered";
    }
    if (item.type !== "agent" || item.response.clientTurnId !== target
      || (item.response.sessionId || item.response.session_id || chat.sessionId) !== chat.sessionId) continue;
    if (item.response.consumedSteerInputIds?.includes(inputId)) return "steered";
    if (item.response.deferredSteerFollowups?.some(row => row.inputId === inputId && row.queueId)) return "queued";
  }
}

export function restoreRuntimeFollowup(entry: AgentRuntimeFollowup, chat: ChatThread, existingTurn?: QueuedTurn) {
  const laneId = entry.sessionId;
  const runtimeSessionId = entry.runtimeSessionId || chat.sessionId || laneId;
  const staleBranch = !followsChatSession(chat, runtimeSessionId);
  const savedItem = chat.items.find((item): item is Extract<ConversationItem, { type: "user" }> => (
    item.type === "user" && item.clientTurnId === entry.clientTurnId
    && (!staleBranch || (item.queueEnvelope?.sessionId === runtimeSessionId && item.queueEnvelope.queueId === entry.queueId))
  ));
  if (!staleBranch && recordedSteerOutcome(chat, entry.clientTurnId, entry.targetClientTurnId) === "steered") return;
  // The backend can dispatch this relay using the durable transcript.
  // Wait for its attributed row before restoring it into the local UI.
  if (isAgentRelayInput(entry.clientTurnId) && !(savedItem && (savedItem.deliveryMode === "trigger_turn"
    || isRelayReplay(entry.clientTurnId)))) return;
  // Queue metadata owns the selection and order. Inline bodies only live in
  // the chat vault, which can assign a reference after the original enqueue.
  const attachments = (entry.attachments as ChatAttachment[] | undefined)?.map(ref => {
    const local = savedItem?.attachments?.find(item => item.id === ref.id);
    return local && (!ref.payloadHash || ref.payloadHash === local.payloadHash)
      ? { ...local, ...ref } : ref;
  }) ?? savedItem?.attachments ?? [];
  const unresolvedAttachment = resolveAttachmentPayloadReferences(attachments, chat.attachmentPayloads)
    .some((resolved, index) => (attachments[index].payloadKind === "data_url" && !resolved.dataUrl)
      || (attachments[index].payloadKind === "text" && typeof resolved.text !== "string")
      || (!savedItem && attachments[index].payloadKind !== "vault_file"));
  const pending = entry.status === "pending";
  // A server-side pending row cannot undo a local Stop with an unconfirmed cancellation.
  const status: QueuedTurn["queueStatus"] = staleBranch || (pending && existingTurn?.queueStatus === "paused") ? "paused" : pending
    ? (unresolvedAttachment ? "paused" : "queued")
    : entry.status === "paused" ? "paused" : "delivery_unverified";
  const agentMode = resolveAgentMode(
    entry.agentMode ?? savedItem?.agentMode ?? savedItem?.queueEnvelope?.agentMode,
    entry.planMode ?? savedItem?.planMode ?? savedItem?.queueEnvelope?.planMode,
  );
  // An entry with a recorded mode also records "follow main" by omitting its route.
  const subAgentRoute = normalizeSubAgentRoute(entry.agentMode ? entry.subAgentRoute
    : entry.subAgentRoute ?? savedItem?.subAgentRoute ?? savedItem?.queueEnvelope?.subAgentRoute);
  const turn: QueuedTurn = {
    agentMode,
    subAgentRoute,
    planMode: agentMode === "plan",
    unityCaptureRequested: savedItem?.unityCaptureRequested,
    id: entry.clientTurnId,
    text: entry.message ?? savedItem?.text ?? "",
    relayAttribution: savedItem && relayAttribution(savedItem),
    attachments,
    provider: entry.provider || "",
    providerLabel: entry.providerLabel || entry.provider || "",
    model: entry.model || "",
    thinkingLevel: entry.thinkingLevel,
    chatId: chat.id,
    sessionId: runtimeSessionId,
    projectPath: entry.projectPath || entry.projectRoot || chat.projectPath,
    projectType: entry.projectType || chat.projectType,
    queuedFrom: true,
    queueId: entry.queueId,
    queueLaneId: laneId,
    queueSequence: entry.sequence,
    queueStatus: status,
    deferredSteer: existingTurn?.deferredSteer || Boolean(entry.targetClientTurnId && !isAgentRelayInput(entry.clientTurnId)),
    staleBranch,
    onCompletedReply: !staleBranch ? existingTurn?.onCompletedReply : undefined,
  };
  return { turn, savedItem, runtimeSessionId, staleBranch, status, agentMode, subAgentRoute, attachments };
}
