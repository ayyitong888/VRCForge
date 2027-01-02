import type { ChatToolDetailRef, AgentContextUsage, AgentMode, AgentRuntimeResponse, AgentShellResult, CompactionRecoveryEntry, RuntimeProviderDetail, RuntimeToolPagination, RuntimeTurnLineage, RuntimeWebSearch, SubAgentRoute, SubAgentTask } from "./api";
import type { AgentProviderRetryState, AgentRuntimePhase } from "./chat-streaming";

export const SELECTED_TEXT_ATTACHMENT_NAME = "Selected text";

export function isSelectedTextAttachment(attachment: Pick<ChatAttachment, "id" | "name">): boolean {
  return attachment.name === SELECTED_TEXT_ATTACHMENT_NAME && !attachment.id?.startsWith("att-");
}

export type ProjectType = "general" | "unity";

export type ChatAttachment = {
  id: string;
  name: string;
  size: number;
  type: string;
  dataUrl?: string;
  text?: string;
  /** Original selected text retained when the user edits a quote chip. */
  originalText?: string;
  /**
   * "vault_file" marks a binary stored in the backend's on-disk attachment
   * vault: the message carries metadata + payloadHash only and the bytes
   * never enter a model prompt.
   */
  payloadKind?: "data_url" | "text" | "metadata" | "vault_file";
  /** Stable local reference to the payload held in the owning chat's vault. */
  payloadHash?: string;
  /** Vault reference retained alongside a verified inline image payload. */
  vaultPayloadHash?: string;
  /** Backend vault format kind (zip / unitypackage / png / ...). */
  vaultKind?: string;
  truncated?: boolean;
  error?: string;
};

/**
 * Payloads are persisted once per chat, while individual message attachments
 * retain only their metadata plus payloadHash.  This keeps transcript history
 * useful without duplicating an attachment body into every model request.
 */
export type ChatAttachmentPayload = {
  payloadHash: string;
  payloadKind: "data_url" | "text";
  text?: string;
  dataUrl?: string;
};

/**
 * A body-free attachment reference retained after its original conversation
 * turn was replaced by context compaction.  The payload remains solely in the
 * owning chat's content-addressed vault.
 */
export type CompactedAttachmentReference = {
  id: string;
  name: string;
  size: number;
  type: string;
  payloadKind: "data_url" | "text" | "vault_file";
  payloadHash: string;
  vaultPayloadHash?: string;
  vaultKind?: string;
  truncated?: boolean;
};

export type ComposerActionId = "attach" | "screenshot" | "annotation" | "browser" | "plan" | "orchestrator";

export type ComposerAction = {
  id: ComposerActionId;
  label: string;
  description: string;
  disabled?: boolean;
  disabledReason?: string;
};

export type ComposerSlashCommand = {
  name: string;
  title: string;
  action?: ComposerAction;
};

export type ContextUsage = {
  used: number;
  limit: number;
  limitKnown: boolean;
  source: "provider_usage" | "compaction_estimate" | "unavailable";
  exact: boolean;
  cached?: boolean;
  previousTurn?: boolean;
  updatedAt?: string;
  workBudgetTokens?: number;
  peakInputTokens?: number;
  lastInputTokens?: number;
  cumulativeInputTokens?: number;
  cacheHitRatio?: number;
  cacheUsageStatus?: "complete" | "incomplete" | "unknown";
  cacheStats?: AgentContextUsage["cacheStats"];
  ratio: number;
  label: string;
  title: string;
  warning: boolean;
};

export type ChatCompactionState = {
  generation: string;
  status: "idle" | "prefire" | "ready" | "compacting" | "applied" | "failed" | "suppressed" | "cancelled";
  trigger?: "manual" | "auto";
  phase?: "standalone" | "pre_turn" | "mid_turn";
  sourceDigest?: string;
  summaryDigest?: string;
  beforeTokens?: number;
  afterTokens?: number;
  pressure?: boolean;
  contextLimit?: number;
  minimumReductionTokens?: number;
  targetAfterTokens?: number;
  provider?: string;
  model?: string;
  entryCount?: number;
  retainedEntryCount?: number;
  fidelity?: "full" | "fitted" | "fallback";
  attempts?: number;
  prefireOutcome?: "hit" | "waste";
  latencyMs?: number;
  retainedSummaryCharacters?: number;
  suppressionReason?: string;
  startedAt?: string;
  completedAt?: string;
  failureClass?: string;
  message?: string;
  providerError?: RuntimeProviderDetail;
  /** Aggregated provider usage for compact attempts; never feeds contextUsageCache. */
  providerUsage?: AgentContextUsage;
};

/** Durable, non-CoT projection of one runtime occurrence in a turn. */
export type ChatTimelineEventKind =
  | "phase"
  | "planner"
  | "reasoning"
  | "tool_call"
  | "tool_result"
  | "file_edit"
  | "command"
  | "subagent"
  | "context_compaction"
  | "assistant";

export type ChatTimelineEvent = {
  id: string;
  sequence: number;
  timestamp: string;
  kind: ChatTimelineEventKind;
  /** Optional owner identity for lifecycle events; absent on legacy records. */
  sessionId?: string;
  turnId?: string;
  clientTurnId?: string;
  /** Safe display projection only; never raw prompt/CoT/credentials/arguments. */
  payload: {
    detailRef?: ChatToolDetailRef;
    label?: string;
    summary?: string;
    status?: string;
    tool?: string;
    phase?: string;
    messageId?: string;
    authorRole?: "model" | "runtime";
    batchActionId?: string;
    callEventId?: string;
    correctionForActionId?: string;
    targetLabel?: string;
    projectLabel?: string;
    targetCount?: number;
    itemId?: string;
    regime?: "raw" | "summary";
    durationMs?: number;
    providerRequestIndex?: number;
    startedAt?: string;
    fileTargetId?: number;
    actionId?: string;
    pagination?: RuntimeToolPagination;
    captures?: Array<{ angle?: string; preview: { schema: string; mimeType: string; captureId: string; resourceUri: string } }>;
    webSearch?: RuntimeWebSearch;
    webSearchTrusted?: "provider_receipt_v1";
    subagentStatus?: "created" | "started" | "completed" | "failed";
    dispatchBatchId?: string;
    subagentRole?: string;
    subagentProvider?: string;
    subagentModel?: string;
    subagentThinkingLevel?: string;
    subagentReportedModel?: string;
  };
};

type SystemTriggerItem = {
  id: string;
  type: "system_trigger";
  text: string;
  clientTurnId?: string;
  createdAt?: string;
};

/** Exact live consumption receipt. The settled response carries the durable IDs. */
export const steerConsumptionOwner = Symbol("steerConsumptionOwner");
export type SteerConsumptionOwner = { sessionId: string; clientTurnId: string; turnId?: string };

export type GoalTriggerItem = SystemTriggerItem & { source: "goal"; goalDeliveryId: string };

export type ConversationItem = { forkInherited?: boolean } & (
  | { id: string; type: "user"; text: string; computerUse?: boolean; unityCaptureRequested?: boolean; goalDeliveryId?: string; plannerRoute?: { provider: string; providerLabel: string; model: string; thinkingLevel?: string }; agentMode?: AgentMode; subAgentRoute?: SubAgentRoute; planMode?: boolean; attachments?: ChatAttachment[]; queuedFrom?: boolean; [steerConsumptionOwner]?: SteerConsumptionOwner; composerQueued?: boolean; queueStatus?: "steering" | "queued" | "waiting_for_resources" | "delivery_unverified" | "paused" | "cancelled"; clientTurnId?: string; queueEnvelope?: { agentMode?: AgentMode; thinkingLevel?: string; subAgentRoute?: SubAgentRoute; planMode?: boolean; provider?: string; providerLabel?: string; model?: string; contextLimit?: number; projectPath?: string; projectType?: ProjectType; sessionId?: string; laneId?: string; computerUseVisualTheme?: "light" | "dark"; computerUseVisualAccent?: string; queueId?: string; sequence?: number }; deliveryMode?: "queue_only" | "trigger_turn"; forwardedByAgent?: boolean; forwardedFrom?: { sourceChatId?: string; sourceClientTurnId?: string; sourceActionId?: string }; createdAt?: string }
  | GoalTriggerItem
  | SystemTriggerItem & { source: "subagent" }
  | { id: string; type: "question_answer"; questionId: string; originClientTurnId?: string; originTurnId?: string; askedAt?: string; header?: string; question?: string; questionKind?: string; answerAction?: "option" | "custom" | "skip"; selectedOptionId?: string; text: string; revision?: number; updatedAt?: string; attachments?: ChatAttachment[] }
  | RuntimeTurnLineage & { id: string; type: "streaming"; clientTurnId: string; sessionId?: string; turnId?: string; text: string; phase?: AgentRuntimePhase; phaseStartedAt?: string; turnSeq?: number; runningTool?: string; activeCallId?: string; stopRequested?: boolean; timeline?: ChatTimelineEvent[]; providerRequestIndex?: number; providerLastActivityAt?: string; providerResponding?: boolean; providerRetry?: AgentProviderRetryState; contextUsage?: AgentContextUsage; providerLabel?: string; model?: string; createdAt?: string }
  | { id: string; type: "agent"; response: AgentRuntimeResponse; timeline?: ChatTimelineEvent[]; compactionRecovery?: CompactionRecoveryEntry[]; elapsedSeconds?: number; providerLabel?: string; model?: string; createdAt?: string; completedAt?: string }
  | { id: string; type: "result"; detailRef?: ChatToolDetailRef; approvalId: string; result?: AgentShellResult; error?: string; createdAt?: string }
  | { id: string; type: "timeline_event"; event: ChatTimelineEvent; createdAt?: string }
  | {
      id: string;
      type: "approval_revision";
      approvalId: string;
      targetTool: string;
      requestedAt: string;
      reason: string;
      note: string;
      denyReasonCode?: string;
      status: "retrying";
      createdAt?: string;
    }
  | { id: string; type: "error"; text: string; code?: string; createdAt?: string }
  | { id: string; type: "compact"; text: string; detail?: string; status?: "running" | "completed"; timelineEventId?: string; compactionRecovery?: CompactionRecoveryEntry[]; summarizedItemIds?: string[]; blockHandoff?: boolean; lastPublicItemId?: string; contextUsageBoundaryItemId?: string; entryCount?: number; beforeTokens?: number; afterTokens?: number; contextLimit?: number; createdAt?: string }
  | { id: string; type: "subagent"; task: SubAgentTask }
  | { id: string; type: "handoff_card"; cardId: string; handoffId: string; kind: string; payloadDigest: string; sourceChatId?: string; targetChatId?: string; sourceRevision?: number; targetRevision?: number; summary?: Record<string, unknown>; status?: string; initialHandoff?: boolean; handoffSource?: "agent" | "user" });

/** Read state for a released transcript, excluded from JSON persistence. */
export const releasedReply = Symbol("releasedReply");
export type ChatThread = {
  [releasedReply]?: { marker?: string; completed?: string };
  agentMode?: AgentMode;
  subAgentRoute?: SubAgentRoute;
  planMode?: boolean;
  id: string;
  sessionId: string;
  title: string;
  /** Manual titles are user-owned; automatic generation may only fill auto titles. */
  titleSource?: "auto" | "manual";
  /** Explicit acceptance-session marker; never inferred from title or prompt text. */
  isTestChat?: boolean;
  projectPath: string;
  projectType?: "general" | "unity";
  createdAt?: string;
  updatedAt?: string;
  agentName?: string;
  pinned?: boolean;
  archived?: boolean;
  forkedFromChatId?: string;
  forkSourceTitle?: string;
  forkPointMessageId?: string;
  forkPointSeq?: number;
  forkInheritedItemCount?: number;
  forkCheckpointId?: string;
  forkDraft?: string;
  revision?: number;
  /** Last viewed reply ID. Older saves used this field for that receipt's timestamp. */
  lastViewedAt?: string;
  /** Successful compaction exhausted this conversation's input headroom. */
  compaction?: ChatCompactionState;
  contextUsageCache?: AgentContextUsage;
  attachmentPayloads?: Record<string, ChatAttachmentPayload>;
  compactedAttachmentRefs?: CompactedAttachmentReference[];
  /** Lightweight archive refs for cold compaction recovery; source text is not client-resident. */
  compactionRecoveryRefs?: Array<{ schema: string; digest: string; chatId: string; itemId: string; itemType: "agent" | "compact"; sha256: string; uncompressedBytes: number; compressedBytes: number; codec: "gzip" }>;
  items: ConversationItem[];
};

export type ApprovalActionState = "approve" | "reject" | "modify";
