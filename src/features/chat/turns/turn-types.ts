import type { AgentMode, SubAgentRoute } from "../../../lib/api/types";
import type { ChatAttachment, ChatThread, ConversationItem } from "../../../lib/chat-types";
import type { AgentRelayAttribution } from "../../../lib/chat-relay-presentation";

export type QueuedTurn = {
  agentMode?: AgentMode;
  thinkingLevel?: string;
  subAgentRoute?: SubAgentRoute;
  planMode?: boolean;
  unityCaptureRequested?: boolean;
  id: string;
  text: string;
  relayAttribution?: AgentRelayAttribution;
  attachments: ChatAttachment[];
  providerLabel: string;
  provider: string;
  model: string;
  contextLimit?: number;
  queuedFrom?: boolean;
  chatId?: string;
  sessionId?: string;
  projectPath?: string;
  projectType?: "general" | "unity";
  goalDelivery?: {
    deliveryId: string;
    userItemId: string;
    agentItemId: string;
  };
  computerUseVisualTheme?: "light" | "dark";
  computerUseVisualAccent?: string;
  queueId?: string;
  queueLaneId?: string;
  queueSequence?: number;
  queueStatus?: "steering" | "queued" | "waiting_for_resources" | "delivery_unverified" | "paused" | "cancelled";
  deferredSteer?: boolean;
  queueActionError?: { action: "enqueue" | "steer" | "edit" | "remove"; failure: "timed_out" | "failed" };
  staleBranch?: boolean;
  queueTransition?: "enqueue" | "dispatch";
  /** Live composer callback, omitted from persisted queue records. */
  onCompletedReply?: (reply: string, sessionId: string, agentItemId: string) => void;
};

export type CurrentTurn = {
  chatId: string;
  agentMode?: AgentMode;
  subAgentRoute?: SubAgentRoute;
  planMode?: boolean;
  clientTurnId: string;
  sessionId?: string;
  text: string;
  startedAt: number;
  providerLabel: string;
  model: string;
};

export type SubmitTurnOptions = {
  deliveryMode?: "steer" | "queue";
};

export type QueuedTurnEdit = Partial<Pick<QueuedTurn,
  "text" | "attachments" | "agentMode" | "subAgentRoute" | "planMode" | "provider" | "providerLabel" | "model" | "thinkingLevel" | "contextLimit"
  | "projectPath" | "projectType" | "computerUseVisualTheme" | "computerUseVisualAccent"
>>;

export type RunSingleTurnOptions = {
  baseItems?: ConversationItem[];
  attachmentPayloads?: ChatThread["attachmentPayloads"];
  compactedAttachmentRefs?: ChatThread["compactedAttachmentRefs"];
  sessionId?: string;
  restoreOnFailure?: {
    items: ConversationItem[];
    sessionId: string;
    title?: string;
    updatedAt?: string;
  };
  onFailure?: (message: string) => void;
};

export type InternalRunSingleTurnOptions = RunSingleTurnOptions & {
  background?: boolean;
  abortController?: AbortController;
  onPendingChild?: (sessionId: string) => void;
};

export type PrepareTurnContextInput = {
  endpoint: string;
  chatId: string;
  turn: QueuedTurn;
  signal: AbortSignal;
  pinnedSessionId?: string;
};

export type PreparedTurnContext = {
  attachmentPayloads?: ChatThread["attachmentPayloads"];
  compactedAttachmentRefs?: ChatThread["compactedAttachmentRefs"];
  baseItems: ConversationItem[];
  sessionId?: string;
  compactionGeneration?: string;
};

export type SubmitTurnResult = "started" | "steered" | "queued" | "not_accepted" | "failed";
