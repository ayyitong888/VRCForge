import type { AgentRuntimeFollowup } from "../../../lib/api/agent-runtime";
import type { ChatAttachment, ChatThread, ConversationItem } from "../../../lib/chat-types";
import { normalizeSubAgentRoute, resolveAgentMode } from "../../../lib/agent-mode";
import { isAgentRelayInput, isRelayReplay, relayAttribution } from "../../../lib/chat-relay-presentation";
import { followsChatSession } from "./turn-ownership";
import type { QueuedTurn } from "./turn-types";

export function restoreRuntimeFollowup(entry: AgentRuntimeFollowup, chat: ChatThread, existingTurn?: QueuedTurn) {
  const laneId = entry.sessionId;
  const runtimeSessionId = entry.runtimeSessionId || chat.sessionId || laneId;
  const staleBranch = !followsChatSession(chat, runtimeSessionId);
  const savedItem = chat.items.find((item): item is Extract<ConversationItem, { type: "user" }> => (
    item.type === "user" && item.clientTurnId === entry.clientTurnId
    && (!staleBranch || (item.queueEnvelope?.sessionId === runtimeSessionId && item.queueEnvelope.queueId === entry.queueId))
  ));
  // The backend can dispatch this relay using the durable transcript.
  // Wait for its attributed row before restoring it into the local UI.
  if (isAgentRelayInput(entry.clientTurnId) && !(savedItem && (savedItem.deliveryMode === "trigger_turn"
    || isRelayReplay(entry.clientTurnId)))) return;
  const attachments = savedItem?.attachments || (entry.attachments || []) as ChatAttachment[];
  const unresolvedAttachment = attachments.some((attachment) => (
    !savedItem && attachment.payloadKind !== "vault_file"
  ));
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
    text: savedItem?.text || entry.message || "",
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
    staleBranch,
    onCompletedReply: !staleBranch ? existingTurn?.onCompletedReply : undefined,
  };
  return { turn, savedItem, runtimeSessionId, staleBranch, status, agentMode, subAgentRoute, attachments };
}
