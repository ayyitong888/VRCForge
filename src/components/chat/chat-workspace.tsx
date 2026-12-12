import { AlertTriangle, ArrowDown, ArrowUp, HelpCircle, ListEnd, Loader2, MoreHorizontal, Paperclip, Pause, Pencil, Play, X } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState, type ComponentProps, type FormEvent, type Ref, type RefObject } from "react";
import { useTranslation } from "react-i18next";
import { updateAgentGoal } from "../../lib/api";
import type { AgentApproval, AgentGoal, AgentGoalBackgroundAcknowledgement, AgentGoalDelivery, AgentGoalProviderWarning, AgentGoalRenderedRecap, AgentMode, AgentQuestion, AgentRuntimeResponse, AgentRuntimeRun, PermissionState, SubAgentRoute } from "../../lib/api";
import { dismissNewSessionReminder, isNewSessionReminderDismissed, type RunningEnterAction } from "../../lib/app-preferences";
import type {
  ApprovalActionState,
  ChatAttachment,
  ComposerAction,
  ComposerActionId,
  ContextUsage,
  ChatCompactionState,
  ConversationItem,
} from "../../lib/chat-types";
import { useChatInputPrediction, type PredictionOptions } from "../../hooks/use-chat-input-prediction";
import { Composer } from "./composer";
import { useComposerDraftSubscription, type ComposerDraftStore } from "../../hooks/use-composer-draft";
import { AgentQuestionCard, isManualActionQuestion } from "./agent-question-card";
import { projectAgentQuestionContinuation, questionContinuationCancelTarget, questionContinuationDisplay } from "../../hooks/use-runtime-turn-continuation";
import { BackgroundGoalCatchUpCard } from "./background-goal-catch-up-card";
import { ConversationCard, MessageDateSeparator } from "./conversation-card";
import { SharedTurnProcessHeader, type SharedTurnProcess } from "./conversation-timeline";
import { ChatMarkdown } from "./chat-markdown";
import { SessionHandoffCard } from "./session-handoff-card";
import { SessionHandoffSend, type SessionHandoffTargetChat } from "./session-handoff-send";
import { ChatForkBoundary, ChatForkCheckpointNotice } from "./chat-fork-boundary";
import { ScopedPendingApprovalCard } from "../approvals/scoped-pending-approval-card";
import { ActionDialog } from "../ui/action-dialog";
import { Button } from "../ui/button";
import { matchPathToSkillRuntimeOperation, type PathToSkillOperationSummary } from "../../lib/path-to-skill-context";

import { mergeConversationTimelineItems } from "../../lib/chat-thread";
import { projectSubAgentRegistry } from "../../lib/subagent-ui";
import type { SubAgentTask } from "../../lib/api/sub-agents";
import { projectConversationSteeringMessages } from "../../lib/chat-steering-projection";
import { useChatQuestionSources } from "../../hooks/use-chat-question-sources";
import type { HistoryTimelinePage } from "../../hooks/use-chat-history-timeline";
import { agentReplyPreviewText, conversationItemRenderKey, copyableAgentDialogueText } from "../../lib/conversation-utils";
import type { AttachmentPayloadVault } from "../../lib/attachment-payloads";
import { conversationRoundDateSeparators } from "../../lib/message-time";
import { projectConversationTasks } from "../../lib/chat-task-projection";
import { conversationItemStart, projectConversationLayoutBlocks, projectProcessRounds, type ChatProcessRound } from "../../lib/chat-process-rounds";
import { projectQuestionVisualOwners } from "../../lib/chat-question-ownership";
import { responseWithItemTimeline, capturePreviewsForQuestion, runtimePendingQuestionId } from "../../lib/chat-timeline-presentation";
import { ChatTranscriptViewport, type TranscriptViewportHandle } from "./chat-transcript-viewport";
import { ChatPositionRail, type ChatPositionMarker } from "./chat-position-rail";
import { isExternalRuntimeStream } from "../../lib/runtime-stream-owner";
import { automaticTurnWaitStage, isActiveRuntimeRunStatus, runtimeTurnActivityStatus } from "../../lib/runtime-run-status";
import { chatCompactionStatusForDisplay, contextPressureRatio } from "../../lib/chat-compaction-state";
import { chatDeepLink } from "../../lib/chat-deep-link";
import { useQuestionDockPresentation } from "../../lib/chat-question-dock";

type ComposerPrediction = {
  options: Omit<PredictionOptions, "hasDraft">;
};

function PredictiveComposer({ prediction, ...props }: ComponentProps<typeof Composer> & { prediction: ComposerPrediction }) {
  const controller = useChatInputPrediction({ ...prediction.options, hasDraft: Boolean(props.input),
    eligible: prediction.options.eligible && !props.attachments?.length });
  return <Composer {...props} inputSuggestion={controller.suggestion} onInputActivity={controller.onInputActivity}
    onDismissInputSuggestion={controller.dismiss}
    setInput={(value) => { controller.onInputActivity(); props.setInput(value); }} />;
}

function DraftComposer({ draftStore, draftScope, prediction, input, attachments = [], ...props }: ComponentProps<typeof Composer> & {
  draftStore?: ComposerDraftStore;
  draftScope: string;
  prediction?: ComposerPrediction;
}) {
  const draft = useComposerDraftSubscription(draftStore, draftScope, { input, attachments });
  const composer = { ...props, input: draft.input, attachments: draft.attachments,
    onRemoveUnityCapture: draftStore && !draft.unityCaptureRequested ? undefined : props.onRemoveUnityCapture };
  return prediction ? <PredictiveComposer {...composer} prediction={prediction} /> : <Composer {...composer} />;
}

function NewSessionReminder({ chatId, generation }: { chatId: string; generation: string }) {
  const { t } = useTranslation();
  const [dismissed, setDismissed] = useState(() => isNewSessionReminderDismissed(chatId, generation));
  if (dismissed) return null;
  return <ActionDialog onClose={() => {
    dismissNewSessionReminder(chatId, generation);
    setDismissed(true);
  }} action={{
    title: t("compact.newSessionReminderTitle"),
    description: t("compact.newSessionReminderDescription"),
    confirmLabel: t("compact.newSessionReminderButton"),
  }} />;
}

function formatGoalElapsed(totalSeconds: number): string {
  const seconds = Math.max(0, Math.round(totalSeconds));
  if (seconds < 60) return String(seconds) + "s";
  const minutes = Math.floor(seconds / 60);
  const rest = seconds % 60;
  return String(minutes) + "m " + String(rest) + "s";
}

function GoalElapsed({ goal }: { goal: AgentGoal }) {
  const { t } = useTranslation();
  const [tick, setTick] = useState(0);
  useEffect(() => {
    setTick(0);
    if (goal.status !== "active") return;
    const timer = window.setInterval(() => setTick(value => value + 1), 1000);
    return () => window.clearInterval(timer);
  }, [goal.status, goal.elapsedSeconds]);
  return <>{t("goal.elapsed", { time: formatGoalElapsed((goal.elapsedSeconds ?? 0) + tick) })}</>;
}

export type QueuedChatTurn = {
  id: string;
  text: string;
  attachments: ChatAttachment[];
  queueStatus?: "steering" | "queued" | "waiting_for_resources" | "delivery_unverified" | "paused" | "cancelled";
  queueActionError?: { action: "enqueue" | "steer" | "edit" | "remove"; failure: "timed_out" | "failed" };
  staleBranch?: boolean;
  queueTransition?: "enqueue" | "dispatch";
  composerQueued?: boolean;
};

const QUEUE_VISIBLE_ROWS = 5;
const NO_QUESTIONS: AgentQuestion[] = [];

function PendingQueuedTurnCard({
  turn,
  sending,
  onEdit,
  onRemove,
  onSteer,
  onResume,
}: {
  turn: QueuedChatTurn;
  sending: boolean;
  onEdit?: (turnId: string) => void | Promise<unknown>;
  onRemove?: (turnId: string) => void | Promise<unknown>;
  onSteer?: (turnId: string) => void | Promise<unknown>;
  onResume?: () => void;
}) {
  const { t } = useTranslation();
  const [activeAction, setActiveAction] = useState<"steer" | "edit" | "remove" | null>(null);
  const busy = activeAction !== null || Boolean(turn.queueTransition);
  const actionErrorText = turn.queueActionError?.failure === "timed_out"
    ? t("chat.queueActionTimedOut") : t("chat.queueActionFailed");
  const runAction = async (action: "steer" | "edit" | "remove", callback?: (turnId: string) => void | Promise<unknown>) => {
    if (busy) return;
    setActiveAction(action);
    try {
      await callback?.(turn.id);
    } finally {
      setActiveAction(null);
    }
  };
  const firstAttachment = turn.attachments[0];
  const imagePreview = firstAttachment?.type.startsWith("image/") ? firstAttachment.dataUrl : undefined;
  return (
    <div className="group flex h-9 items-center gap-2 px-3" data-chat-pending-turn={turn.id}>
      <ListEnd className="h-3.5 w-3.5 shrink-0 text-muted-foreground/60" aria-hidden="true" />
      {firstAttachment ? (
        <span className="flex shrink-0 items-center gap-1 text-xs text-muted-foreground" data-app-tooltip={turn.attachments.map((attachment) => attachment.name).join(", ")} data-chat-pending-turn-attachments>
          {imagePreview ? <img src={imagePreview} alt={firstAttachment.name} className="h-6 w-6 rounded object-contain" /> : <Paperclip className="h-4 w-4" aria-hidden="true" />}
          {turn.attachments.length > 1 ? <span>{turn.attachments.length}</span> : null}
        </span>
      ) : null}
      <p className="min-w-0 flex-1 truncate text-sm" data-chat-pending-turn-preview>{turn.text || t("chat.pendingQueue")}</p>
      <div className="flex shrink-0 items-center gap-0.5 text-muted-foreground/70 group-hover:text-muted-foreground group-focus-within:text-muted-foreground">
        {turn.queueActionError ? <span id={`chat-pending-action-status-${turn.id}`} role="status" aria-live="polite" data-chat-pending-action-status data-app-tooltip={actionErrorText} className="max-w-48 truncate text-[10px] text-destructive">{actionErrorText}</span> : null}
        {sending && !turn.staleBranch ? (
          <Button type="button" variant="ghost" size="icon-sm" className="p-0" data-app-tooltip={turn.queueActionError?.action === "steer" ? actionErrorText : t("chat.sendQueuedNow")} aria-label={t("chat.sendQueuedNow")} aria-describedby={turn.queueActionError?.action === "steer" ? `chat-pending-action-status-${turn.id}` : undefined} disabled={busy} onClick={() => void runAction("steer", onSteer)} data-chat-pending-turn-steer={turn.id}>
            <ArrowUp className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
        ) : null}
        {!sending && !turn.staleBranch && !turn.queueTransition && onResume ? <Button type="button" variant="ghost" size="icon-sm" className="p-0" data-app-tooltip={t("chat.resumeFollowups")} aria-label={t("chat.resumeFollowups")} onClick={onResume} data-chat-resume-followups><Play className="h-3.5 w-3.5" aria-hidden="true" /></Button> : null}
        <Button type="button" variant="ghost" size="icon-sm" className="p-0"
          aria-label={t("chat.editQueued")} data-app-tooltip={turn.queueActionError?.action === "edit" ? actionErrorText : t("chat.editQueued")} aria-describedby={turn.queueActionError?.action === "edit" ? `chat-pending-action-status-${turn.id}` : undefined} disabled={busy}
          onClick={async () => {
            await runAction("edit", onEdit);
          }}
          data-chat-pending-turn-edit={turn.id}
        >
          <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
        </Button>
        <Button type="button" variant="ghost" size="icon-sm" className="p-0" aria-label={t("chat.removeQueued")} data-app-tooltip={turn.queueActionError?.action === "remove" ? actionErrorText : t("chat.removeQueued")} aria-describedby={turn.queueActionError?.action === "remove" ? `chat-pending-action-status-${turn.id}` : undefined} disabled={busy} onClick={() => void runAction("remove", onRemove)} data-chat-pending-turn-remove={turn.id}>
          <X className="h-3.5 w-3.5" aria-hidden="true" />
        </Button>
      </div>
    </div>
  );
}

export function ChatWorkspace({
  projectPromptTitle,
  conversationPending = false,
  conversationPendingMessage,
  developerOptionsEnabled,
  readOnlyHistory = false,
  historyTimelinePageFor, chatNavigationTurns, onLoadNavigationTurn, onPreviewNavigationTurn,
  prediction,
  composerDraftStore,
  composerDraftScope = "",
  input = "",
  setInput,
  inputSuggestion,
  onInputActivity,
  onDismissInputSuggestion,
  sending,
  queueAllowed,
  stopRequested,
  runningEnterAction,
  permission,
  onSubmit,
  onQueue,
  onSteerNow,
  onStop,
  onResumeQueue,
  onCancelQueue,
  onEditQueuedTurn,
  onRemoveQueuedTurn,
  onSteerQueuedTurn,
  onSwitchMode,
  agentMode,
  onAgentModeChange,
  subAgentRoute,
  onSubAgentRouteChange,
  subAgentRouteEndpoint,
  mainProvider,
  savedProviderBaseUrls,
  planMode = false,
  onPlanModeChange,
  onRemoveUnityCapture,
  commands,
  actions,
  onAction,
  disabledReason,
  attachments = [],
  onAttachFiles,
  onRemoveAttachment,
  contextUsage,
  compaction,
  onCancelCompaction,
  onRetryCompaction,
  onNewConversationWithHandoff,
  selectedContextLimit,
  handoffSourceChatId,
  providerLabel,
  model,
  providerReasoningEndpoint,
  providerReasoningCredentialFingerprint,
  providerReasoningLevel,
  onProviderReasoningActivated,
  onOpenModelSettings,
  activeGoal,
  onGoalChanged,
  goalEndpoint,
  resourceImageEndpoint,
  resourceChatId,
  runtimeSessionId,
  resourceProjectPath,
  projects,
  onBindProject,
  conversation,
  subAgentTasks,
  onOpenSubAgent,
  attachmentPayloads,
  queued,
  agentQuestions,
  dismissedQuestionIds,
  backgroundGoalDeliveries,
  backgroundGoalProviderWarnings,
  onBackgroundGoalCatchUpRendered,
  onBackgroundGoalProviderWarningsRendered,
  onBackgroundGoalCatchUpDismiss,
  onAnswerQuestion,
  onDismissQuestion,
  onQuestionSpeechDismissed,
  onReopenQuestion,
  reviewQuestionReveal,
  onReplyInChat,
  onOpenChatById,
  lookupChatTitle,
  forkedFromChatId,
  forkSourceTitle,
  forkPointMessageId,
  forkCheckpointId,
  deepLinkAnchor,
  onDeepLinkAnchorMissing,
  onRevealDeepLinkItem,
  onForkItem,
  focusInput = false,
  onCancelReply,
  pendingReplyQuestionId = "",
  onStopQuestionContinuation,
  conversationEndRef,
  conversationViewportRef,
  onConversationMouseUp,
  onConversationScroll,
  showScrollToBottom,
  onScrollToBottom,
  pendingApprovalForResponse,
  scopedPendingApprovals,
  approvalReveal,
  approvalActions,
  latestRetryableItemId,
  latestEditableUserItemId,
  editingItemId,
  editingText,
  editSaveDisabledReason,
  editingAttachments,
  onEditItemChangeText,
  onEditItemRemoveAttachment,
  onCopyItem,
  onRetryItem,
  onEditItem,
  onEditItemSave,
  onEditItemCancel,
  onApprove,
  onReject,
  onModifyApproval,
  onOpenDoctor,
  runtimeRuns,
  onSaveOperationAsSkill,
  onAcceptHandoff,
  onDismissHandoff,
  onPauseHandoff,
  onResumeHandoff,
  onReplyHandoff,
  handoffBusyId,
  sessionHandoffEndpoint,
  sessionHandoffSourceChatId,
  sessionHandoffTargetChats,
  sessionHandoffTargetProjects,
  handoffSendOpen,
  onHandoffSendOpenChange,
  beforeHandoffSend,
  onHandoffCreated,
}: {
  projectPromptTitle: string;
  conversationPending?: boolean;
  conversationPendingMessage?: string;
  readOnlyHistory?: boolean;
  chatNavigationTurns?: () => {id: string; preview: string}[] | undefined;
  onLoadNavigationTurn?: (id: string) => Promise<boolean>;
  onPreviewNavigationTurn?: (id: string, signal: AbortSignal) => Promise<string>;
  historyTimelinePageFor?: (item: ConversationItem) => HistoryTimelinePage | undefined;
  prediction?: ComposerPrediction;
  composerDraftStore?: ComposerDraftStore;
  composerDraftScope?: string;
  input?: string;
  setInput: (value: string) => void;
  inputSuggestion?: string;
  onInputActivity?: () => void;
  onDismissInputSuggestion?: () => void;
  sending: boolean;
  queueAllowed: boolean;
  stopRequested?: boolean;
  runningEnterAction?: RunningEnterAction;
  permission?: PermissionState;
  onSubmit: (event?: FormEvent) => void;
  onQueue?: (event?: FormEvent) => void;
  onSteerNow?: (event?: FormEvent) => void;
  onStop?: () => void;
  onResumeQueue?: () => void;
  onCancelQueue?: () => void;
  onEditQueuedTurn?: (turnId: string) => void | Promise<unknown>;
  onRemoveQueuedTurn?: (turnId: string) => void | Promise<unknown>;
  onSteerQueuedTurn?: (turnId: string) => void | Promise<unknown>;
  planMode?: boolean;
  onPlanModeChange?: (enabled: boolean) => void;
  agentMode?: AgentMode;
  onAgentModeChange?: (mode: AgentMode) => void;
  subAgentRoute?: SubAgentRoute;
  onSubAgentRouteChange?: (route: SubAgentRoute | undefined) => void;
  subAgentRouteEndpoint?: string;
  mainProvider?: string;
  savedProviderBaseUrls?: Record<string, string>;
  onRemoveUnityCapture?: () => void;
  onSwitchMode: (mode: PermissionState["executionMode"]) => void;
  commands: Array<{ name: string; title: string }>;
  actions: ComposerAction[];
  onAction: (action: ComposerActionId) => void | Promise<void>;
  disabledReason: string;
  attachments?: ChatAttachment[];
  onAttachFiles: (files: FileList | File[] | null) => void;
  onRemoveAttachment: (id: string) => void;
  contextUsage?: ContextUsage;
  compaction?: ChatCompactionState;
  onCancelCompaction?: () => void;
  onRetryCompaction?: () => void;
  onNewConversationWithHandoff?: () => void;
  selectedContextLimit?: number;
  handoffSourceChatId?: string;
  providerLabel: string;
  model: string;
  providerReasoningEndpoint?: string;
  providerReasoningCredentialFingerprint?: string;
  providerReasoningLevel?: string;
  onProviderReasoningActivated?: () => void | Promise<void>;
  onOpenModelSettings?: () => void;
  activeGoal: AgentGoal | null;
  onGoalChanged: (goal: AgentGoal) => void;
  goalEndpoint: string;
  resourceImageEndpoint?: string;
  resourceChatId?: string;
  runtimeSessionId?: string;
  resourceProjectPath?: string;
  projects: Array<{ key: string; name: string }>;
  onBindProject: (path: string) => void;
  conversation: ConversationItem[];
  subAgentTasks?: SubAgentTask[];
  onOpenSubAgent?: (taskId: string) => void;
  attachmentPayloads?: AttachmentPayloadVault;
  queued: QueuedChatTurn[];
  agentQuestions: AgentQuestion[];
  dismissedQuestionIds?: ReadonlySet<string>;
  backgroundGoalDeliveries: AgentGoalDelivery[];
  backgroundGoalProviderWarnings: AgentGoalProviderWarning[];
  onBackgroundGoalCatchUpRendered: (recaps: AgentGoalRenderedRecap[]) => void;
  onBackgroundGoalProviderWarningsRendered: (warnings: AgentGoalBackgroundAcknowledgement[]) => void;
  onBackgroundGoalCatchUpDismiss: () => void;
  onAnswerQuestion: (questionId: string, optionId: string, value: string) => void | Promise<void>;
  onDismissQuestion: (questionId: string) => void;
  onQuestionSpeechDismissed?: (questionId: string) => void;
  onReopenQuestion?: (questionId: string) => void;
  reviewQuestionReveal?: { questionId: string } | null;
  onReplyInChat?: (questionId: string) => void;
  /** Opens another conversation in this project scope by chat id. */
  onOpenChatById?: (chatId: string) => void;
  lookupChatTitle?: (chatId: string) => string | undefined;
  forkedFromChatId?: string;
  forkSourceTitle?: string;
  forkPointMessageId?: string;
  forkCheckpointId?: string;
  deepLinkAnchor?: { chatId: string; messageId: string; sequence: number };
  onDeepLinkAnchorMissing?: () => void;
  onRevealDeepLinkItem?: (id: string) => boolean;
  onForkItem?: (itemId: string) => void;
  focusInput?: boolean;
  onCancelReply?: () => void;
  pendingReplyQuestionId?: string;
  onStopQuestionContinuation?: (question: AgentQuestion) => void | Promise<void>;
  conversationEndRef: Ref<HTMLDivElement>;
  conversationViewportRef?: RefObject<TranscriptViewportHandle>;
  onConversationMouseUp: () => void;
  onConversationScroll: (scrollElement: HTMLDivElement, edge?: "older" | "newer") => void;
  showScrollToBottom: boolean;
  onScrollToBottom: () => void;
  pendingApprovalForResponse: (response: AgentRuntimeResponse) => AgentApproval | null;
  approvalReveal?: { approvalId: string } | null;
  approvalActions: Record<string, ApprovalActionState>;
  latestRetryableItemId: string;
  latestEditableUserItemId: string;
  editingItemId: string;
  editingText: string;
  editSaveDisabledReason?: string;
  editingAttachments: ChatAttachment[];
  onEditItemChangeText: (value: string) => void;
  onEditItemRemoveAttachment: (attachmentId: string) => void;
  onCopyItem: (item: ConversationItem) => Promise<boolean>;
  onRetryItem: (itemId: string) => void;
  onEditItem: (itemId: string) => void;
  onEditItemSave: () => void;
  onEditItemCancel: () => void;
  scopedPendingApprovals: AgentApproval[];
  onApprove: (approvalId: string, allowFutureCategory?: boolean) => void;
  onReject: (approvalId: string) => void;
  onModifyApproval: (approval: AgentApproval, revisionReason?: string, denyReasonCode?: string) => void;
  onOpenDoctor: () => void;
  runtimeRuns: AgentRuntimeRun[];
  onSaveOperationAsSkill: (summary: PathToSkillOperationSummary) => void;
  onAcceptHandoff?: (handoffId: string) => void;
  onDismissHandoff?: (handoffId: string) => void;
  onPauseHandoff?: (handoffId: string) => void;
  onResumeHandoff?: (handoffId: string) => void;
  onReplyHandoff?: (handoffId: string, text: string) => void;
  handoffBusyId?: string;
  sessionHandoffEndpoint: string;
  sessionHandoffSourceChatId: string;
  sessionHandoffTargetChats: SessionHandoffTargetChat[];
  sessionHandoffTargetProjects?: Array<{ path: string; title: string }>;
  handoffSendOpen: boolean;
  onHandoffSendOpenChange: (open: boolean) => void;
  beforeHandoffSend?: () => Promise<void>;
  onHandoffCreated?: (chatId: string) => void;
  developerOptionsEnabled?: boolean;
}) {
  const { t } = useTranslation();
  const projectedAgentQuestions = useMemo(
    () =>
      agentQuestions.length ? agentQuestions.map((question) => projectAgentQuestionContinuation(question, runtimeRuns)) : NO_QUESTIONS,
    [agentQuestions, runtimeRuns],
  );
  const pendingAgentQuestions = projectedAgentQuestions.filter((question) => questionContinuationDisplay(question) !== "settled");
  const retiredLoopPauses = new Set(projectedAgentQuestions
    .filter((question) => question.retiredLoopPause)
    .map((question) => question.originClientTurnId));
  const activeQuestionContinuation = pendingAgentQuestions.find(
    (question) => questionContinuationDisplay(question) === "active",
  );
  const questionContinuationCanStop = Boolean(activeQuestionContinuation && onStopQuestionContinuation);
  const composerSending = sending || questionContinuationCanStop;
  const composerStopDisabled = Boolean(stopRequested || (!sending && activeQuestionContinuation && (
    String(activeQuestionContinuation.runtimeContinuation?.status || "").toLowerCase() === "cancelling"
    || !questionContinuationCancelTarget(activeQuestionContinuation)
  )));
  const composerStop = !sending && activeQuestionContinuation && onStopQuestionContinuation
    ? () => void onStopQuestionContinuation(activeQuestionContinuation)
    : onStop;
  const pendingQuestionPrompts = pendingAgentQuestions.filter(
    (question) => questionContinuationDisplay(question) === "pending",
  );
  const pendingReplyQuestion = pendingQuestionPrompts.find((question) => question.questionId === pendingReplyQuestionId);
  const approvalBlocksSubmission = !pendingReplyQuestion && scopedPendingApprovals.some((approval) => approval.status === "pending");
  const questionReveal = reviewQuestionReveal ?? undefined;
  const [questionCardVisible, setQuestionCardVisible] = useState(false);
  const replyBanner = pendingReplyQuestion ? (
    <div className="mb-2 flex items-center gap-2 rounded-lg border border-primary/30 bg-primary/5 px-2.5 py-2 text-xs" data-question-reply-mode>
      <span className="min-w-0 flex-1 truncate">{t("questionCard.replyInChat")}: {pendingReplyQuestion.header || pendingReplyQuestion.question || pendingReplyQuestion.questionId}</span>
      <button type="button" className="shrink-0 rounded border border-border px-2 py-1 hover:bg-muted" onClick={onCancelReply}>{t("common.cancel")}</button>
    </div>
  ) : null;
  const { items: registryLifecycle, activeEvents: activeSubAgentEvents } = useMemo(() => projectSubAgentRegistry(
    subAgentTasks || [], t("agent.subagentTask"),
  ), [subAgentTasks, t]);
  const historyQuestions = useChatQuestionSources(conversation, agentQuestions, resourceImageEndpoint,
    runtimeSessionId, resourceProjectPath);
  const itemProjections = useMemo(() => new WeakMap<ConversationItem, ConversationItem>(), [sessionHandoffSourceChatId]);
  const steeringProjection = useMemo(() => projectConversationSteeringMessages(mergeConversationTimelineItems(conversation.filter(
    (item) => item.type !== "user" || item.id === editingItemId || !(item.composerQueued || (
      item.queuedFrom && (item.queueStatus === "queued" || item.queueStatus === "waiting_for_resources"
        || item.queueStatus === "paused" || item.queueStatus === "cancelled")
    )),
  ), registryLifecycle, itemProjections), historyQuestions, runtimeSessionId), [conversation, editingItemId, registryLifecycle, itemProjections, historyQuestions, runtimeSessionId]);
  const { items: conversationItems, rounds: processRounds } = useMemo(() => projectProcessRounds(steeringProjection.items.map((item) => {
    if (item.type !== "question_answer") return item;
    if (item.question !== undefined && item.selectedOptionId !== undefined) return item;
    const receipt = agentQuestions.find((candidate) => candidate.questionId === item.questionId);
    if (!receipt) return item;
    const selectedOptionId = item.selectedOptionId ?? (item.revision !== undefined
      && receipt.questionFeedbackRevision === item.revision ? receipt.selectedOptionId : undefined);
    const question = item.question ?? receipt.question;
    return question !== item.question || selectedOptionId !== item.selectedOptionId
      ? { ...item, question, selectedOptionId }
      : item;
  }), runtimeSessionId), [steeringProjection, agentQuestions, runtimeSessionId]);
  const turnOrigins = new Map<string, Extract<ConversationItem, { type: "agent" | "streaming" }>>();
  for (const item of conversationItems) {
    if (item.type === "agent") {
      const { clientTurnId, turnId, turn_id } = item.response;
      if (clientTurnId) turnOrigins.set(clientTurnId, item);
      const backendTurnId = turnId || turn_id;
      if (backendTurnId) turnOrigins.set(backendTurnId, item);
    } else if (item.type === "streaming") {
      turnOrigins.set(item.clientTurnId, item);
      if (item.turnId) turnOrigins.set(item.turnId, item);
    }
  }
  const questionOrigin = (question: AgentQuestion | undefined) => {
    if (!question) return undefined;
    const clientTurnId = question.originClientTurnId || "";
    return turnOrigins.get(clientTurnId)
      || turnOrigins.get(question.originTurnId || "");
  };
  const isLiveTurn = (origin?: Extract<ConversationItem, { type: "agent" | "streaming" }>) => {
    if (!origin) return false;
    if (origin.type === "streaming") {
      return runtimeTurnActivityStatus(runtimeRuns, origin.sessionId || runtimeSessionId, origin.clientTurnId) !== false;
    }
    const { response } = origin;
    return !origin.completedAt && !response.completedAt
      && runtimeTurnActivityStatus(runtimeRuns, response.sessionId || response.session_id || runtimeSessionId, response.clientTurnId) === true;
  };
  const liveQuestions = pendingQuestionPrompts.filter(question => isLiveTurn(questionOrigin(question)));
  const pendingQuestionsByOrigin = new Map<ConversationItem, AgentQuestion[]>();
  const inlineActionQuestionIds = new Set<string>();
  for (const question of pendingQuestionPrompts) {
    const origin = questionOrigin(question);
    if (!origin || origin.forkInherited) continue;
    const response = origin.type === "agent" ? origin.response : undefined;
    const isPendingReceipt = response && runtimePendingQuestionId(response) === question.questionId;
    if (isManualActionQuestion(question) && (question.needsUserAction === true || isPendingReceipt)) {
      inlineActionQuestionIds.add(question.questionId);
    }
    const questions = pendingQuestionsByOrigin.get(origin) || [];
    const receiptSummary = isPendingReceipt ? response.plan.businessStatus?.userActionSummary : undefined;
    questions.push(receiptSummary && !question.userActionSummary ? { ...question, userActionSummary: receiptSummary } : question);
    pendingQuestionsByOrigin.set(origin, questions);
  }
  const dockQuestions = pendingQuestionPrompts.filter((question) => !inlineActionQuestionIds.has(question.questionId)
    && !dismissedQuestionIds?.has(question.questionId));
  const renderQuestionEntry = (question: AgentQuestion, showPrompt: boolean) => inlineActionQuestionIds.has(question.questionId) ? (
    <AgentQuestionCard key={question.questionId} inlineAction questions={[question]}
      reveal={questionReveal} onAnswerQuestion={onAnswerQuestion} onDismissQuestion={onDismissQuestion}
      onReplyInChat={onReplyInChat} capturePreviewsForQuestion={questionCapturePreviews}
      resourceImageContextForQuestion={questionResourceImageContext} />
  ) : (
    <div key={question.questionId} className="mt-2 space-y-2 text-sm" data-chat-question-prompt={question.questionId}>
      {question.question && showPrompt ? (
        <div data-chat-quote-content><ChatMarkdown text={question.question} /></div>
      ) : null}
      <button type="button" className="inline-flex items-center gap-1.5 rounded-full border border-border px-3 py-1.5 text-sm hover:bg-muted"
        onClick={() => onReopenQuestion?.(question.questionId)} data-chat-answer-question={question.questionId}>
        <HelpCircle className="h-4 w-4" aria-hidden="true" />
        {t("questionCard.answerQuestion")}
      </button>
    </div>
  );
  const conversationRenderScope = sessionHandoffSourceChatId || "chat";
  const sharedRounds = useMemo(() => new WeakMap<ChatProcessRound, {
    header: SharedTurnProcess; segments: SharedTurnProcess[];
  }>(), [conversationRenderScope]);
  const [expandedProcesses, setExpandedProcesses] = useState<Record<string, boolean>>({});
  const historyInteraction = readOnlyHistory ? { inert: "" } : undefined;
  const conversationItemKeyOccurrences = new Map<string, number>();
  const [steeringReveal, setSteeringReveal] = useState<{ ownerKey: string; sequence: number }>();
  const indexedNavigation = useMemo(() => chatNavigationTurns?.(), [chatNavigationTurns]);
  const { navigationMarkers, steeringAnchorsByOwner } = useMemo(() => {
    const occurrences = new Map<string, number>();
    const seenTurns = new Set<string>();
    const markers: ChatPositionMarker[] = [];
    const steeringAnchorsByOwner = new Map<string, Map<string, string>>();
    const responsesByTurn = new Map<string, Extract<ConversationItem, { type: "agent" }>>();
    for (const item of conversationItems) {
      if (item.type === "agent" && item.response.clientTurnId) {
        const last = processRounds.get(item)?.last;
        responsesByTurn.set(item.response.clientTurnId, last?.type === "agent" ? last : item);
      }
    }
    const addUser = (user: Extract<ConversationItem, { type: "user" | "question_answer" }>, key: string, reveal?: ChatPositionMarker["reveal"]) => {
      if (user.text.trim() === "<task-notification-trigger/>") return;
      const turn = user.type === "user" ? user.clientTurnId || user.id : user.id;
      if (seenTurns.has(turn)) return;
      seenTurns.add(turn);
      const preview = user.text.replace(/\s+/g, " ").trim();
      const response = user.type === "user" ? responsesByTurn.get(turn) : undefined;
      markers.push({ id: user.id, key, reveal, preview: preview.length > 96 ? `${preview.slice(0, 95)}…` : preview,
        getAssistantPreview: response ? () => {
          const text = agentReplyPreviewText(responseWithItemTimeline(response)).trim();
          return text.length > 600 ? `${text.slice(0, 599)}…` : text;
        } : undefined,
      });
    };
    for (const item of conversationItems) {
      const renderKey = conversationItemRenderKey(item, conversationRenderScope, occurrences);
      if (item.type === "user" || item.type === "question_answer") {
        addUser(item, renderKey);
        continue;
      }
      const turnId = item.type === "agent" ? item.response.clientTurnId : item.type === "streaming" ? item.clientTurnId : "";
      const initialUser = turnId ? steeringProjection.initialUsersByTurnId.get(turnId) : undefined;
      if (initialUser) {
        addUser(initialUser, conversationItemRenderKey(initialUser, conversationRenderScope, occurrences));
      }
      const turnMessages = [
        ...(item.type === "agent" || item.type === "streaming" ? steeringProjection.messagesByTurn.get(item) || [] : []),
        ...(turnId ? steeringProjection.questionMessages.get(turnId) || [] : []).filter(message => message.kind === "answer").map(message => message.answer),
      ].sort((a, b) => conversationItemStart(a) - conversationItemStart(b));
      if (turnMessages.length) {
        const anchors = new Map<string, string>();
        const reveal = () => {
          historyScrollRef.current?.querySelector<HTMLElement>(`[data-chat-nav-anchor="${CSS.escape(renderKey)}"]`)?.scrollIntoView({ block: "center" });
          const round = processRounds.get(item);
          if (round) setExpandedProcesses((current) => ({ ...current, [round.key]: true }));
          setSteeringReveal((current) => ({ ownerKey: renderKey, sequence: (current?.sequence ?? 0) + 1 }));
          return () => setSteeringReveal(undefined);
        };
        for (const message of turnMessages) {
          if (message.type === "question_answer") {
            addUser(message, message.id);
            continue;
          }
          const key = `${renderKey}:steer:${message.id}`;
          anchors.set(message.id, key);
          addUser(message, key, reveal);
        }
        steeringAnchorsByOwner.set(renderKey, anchors);
      }
    }
    if (indexedNavigation) {
      const visible = new Map(markers.map(marker => [marker.id, marker]));
      const all = indexedNavigation.map(turn => {
        const current = visible.get(turn.id);
        visible.delete(turn.id);
        return current || { ...turn, key: turn.id, offscreen: true };
      });
      return {navigationMarkers: [...all, ...visible.values()], steeringAnchorsByOwner};
    }
    return { navigationMarkers: markers, steeringAnchorsByOwner };
  }, [conversationItems, conversationRenderScope, indexedNavigation, steeringProjection.initialUsersByTurnId, steeringProjection.messagesByTurn, steeringProjection.questionMessages, processRounds]);
  const historyScrollRef = useRef<HTMLDivElement | null>(null);
  const [historyScroller, setHistoryScroller] = useState<HTMLDivElement | null>(null);
  const setHistoryScrollNode = useCallback((node: HTMLDivElement | null) => {
    historyScrollRef.current = node;
    setHistoryScroller(node);
  }, []);
  const localViewportRef = useRef<TranscriptViewportHandle>(null);
  const viewportRef = conversationViewportRef ?? localViewportRef;
  const [deepLinkHighlight, setDeepLinkHighlight] = useState<{ chatId: string; messageId: string; sequence: number } | null>(null);
  const deepLinkHighlightTimer = useRef<number | null>(null);
  const deepLinkHighlightTarget = useRef<HTMLElement | null>(null);
  const deepLinkHighlightOriginalClass = useRef<string | null>(null);
  const deepLinkHighlightOriginalData = useRef<string | null>(null);
  const deepLinkAnchorMissingCallback = useRef(onDeepLinkAnchorMissing);
  deepLinkAnchorMissingCallback.current = onDeepLinkAnchorMissing;
  const clearDeepLinkHighlightTarget = () => {
    if (!deepLinkHighlightTarget.current) return;
    deepLinkHighlightTarget.current.className = deepLinkHighlightOriginalClass.current || "";
    if (deepLinkHighlightOriginalData.current === null) delete deepLinkHighlightTarget.current.dataset.deepLinkHighlight;
    else deepLinkHighlightTarget.current.dataset.deepLinkHighlight = deepLinkHighlightOriginalData.current;
    deepLinkHighlightTarget.current = null;
    deepLinkHighlightOriginalClass.current = null;
    deepLinkHighlightOriginalData.current = null;
  };
  useEffect(() => {
    const anchor = deepLinkAnchor;
    if (!anchor || anchor.chatId !== sessionHandoffSourceChatId || conversationPending || !historyScroller) {
      setDeepLinkHighlight(null);
      return;
    }
    let frame = 0;
    let attempts = 0;
    let highlighted: HTMLElement | null = null;
    const reveal = () => {
      const target = historyScroller.querySelector<HTMLElement>(`[data-conversation-item-id="${CSS.escape(anchor.messageId)}"]`);
      if (!target) {
        const scrolling = attempts > 0 || viewportRef.current?.scrollToMessage(anchor.messageId);
        if (scrolling && ++attempts <= 30) {
          frame = requestAnimationFrame(reveal);
          return;
        }
        setDeepLinkHighlight(null);
        deepLinkAnchorMissingCallback.current?.();
        return;
      }
      if (!onRevealDeepLinkItem?.(anchor.messageId)) target.scrollIntoView({ block: "center", behavior: "smooth" });
      clearDeepLinkHighlightTarget();
      highlighted = target;
      deepLinkHighlightTarget.current = target;
      deepLinkHighlightOriginalClass.current = target.className;
      deepLinkHighlightOriginalData.current = target.dataset.deepLinkHighlight ?? null;
      target.dataset.deepLinkHighlight = "true";
      target.classList.add("rounded-md", "ring-2", "ring-accent", "ring-offset-2", "ring-offset-background");
      setDeepLinkHighlight(anchor);
      if (deepLinkHighlightTimer.current !== null) window.clearTimeout(deepLinkHighlightTimer.current);
      deepLinkHighlightTimer.current = window.setTimeout(() => {
        deepLinkHighlightTimer.current = null;
        if (deepLinkHighlightTarget.current === target) clearDeepLinkHighlightTarget();
        setDeepLinkHighlight(current => current?.sequence === anchor.sequence && current.chatId === anchor.chatId ? null : current);
      }, 1800);
    };
    reveal();
    return () => {
      cancelAnimationFrame(frame);
      if (deepLinkHighlightTimer.current !== null) window.clearTimeout(deepLinkHighlightTimer.current);
      deepLinkHighlightTimer.current = null;
      if (deepLinkHighlightTarget.current === highlighted) clearDeepLinkHighlightTarget();
    };
  }, [conversationPending, deepLinkAnchor?.chatId, deepLinkAnchor?.messageId, deepLinkAnchor?.sequence,
    sessionHandoffSourceChatId, onRevealDeepLinkItem, historyScroller, viewportRef]);
  useEffect(() => () => {
    if (deepLinkHighlightTimer.current !== null) window.clearTimeout(deepLinkHighlightTimer.current);
    clearDeepLinkHighlightTarget();
  }, []);
  const questionCapturePreviews = (question: AgentQuestion) => readOnlyHistory ? [] : capturePreviewsForQuestion(question, conversationItems);
  const questionResourceImageContext = (question: AgentQuestion) => {
    const capturePreviews = questionCapturePreviews(question);
    if (!capturePreviews.length || !resourceImageEndpoint || !resourceChatId || !resourceProjectPath) return undefined;
    const ownerTurn = String(question.originClientTurnId || "").trim();
    return {
      endpoint: resourceImageEndpoint,
      chatId: resourceChatId,
      projectPath: resourceProjectPath,
      sessionId: capturePreviews[0].sessionId,
      clientTurnId: ownerTurn,
    };
  };
  const openQuestion = useQuestionDockPresentation({ chatId: sessionHandoffSourceChatId, sessionId: runtimeSessionId || "",
    conversation, questions: dockQuestions, liveQuestions, reveal: questionReveal, onSpeechDismissed: onQuestionSpeechDismissed });
  const questionOwnership = projectQuestionVisualOwners({
    items: conversationItems,
    pendingQuestionPrompts,
    inlineActionQuestionIds,
    openDockQuestionId: openQuestion?.questionId,
    pendingReplyQuestionId: pendingReplyQuestion?.questionId,
    placedQuestionIds: steeringProjection.placedQuestionIds,
    steeringQuestionMessages: steeringProjection.questionMessages,
  });
  const questionDock = (
    <AgentQuestionCard
      questions={openQuestion && !pendingReplyQuestion ? [openQuestion] : []}
      reveal={questionReveal}
      onAnswerQuestion={onAnswerQuestion}
      onDismissQuestion={onDismissQuestion}
      onVisibilityChange={setQuestionCardVisible}
      onReplyInChat={onReplyInChat}
      capturePreviewsForQuestion={questionCapturePreviews}
      resourceImageContextForQuestion={questionResourceImageContext}
    />
  );
  const taskProjection = useMemo(() => projectConversationTasks(conversationItems, steeringProjection.initialUsersByTurnId, projectedAgentQuestions, processRounds), [conversationItems, steeringProjection, projectedAgentQuestions, processRounds]);
  const roundDateSeparators = useMemo(() => conversationRoundDateSeparators(conversationItems, steeringProjection.initialUsersByTurnId, projectedAgentQuestions, taskProjection), [conversationItems, steeringProjection, projectedAgentQuestions, taskProjection]);
  const layoutBlocks = useMemo(() => projectConversationLayoutBlocks(conversationItems, processRounds), [conversationItems, processRounds]);
  const [goalActionBusy, setGoalActionBusy] = useState(false);
  const [goalActionError, setGoalActionError] = useState("");
  async function setActiveGoalStatus(status: "active" | "paused" | "cancelled") {
    if (!activeGoal || goalActionBusy) return;
    setGoalActionBusy(true);
    setGoalActionError("");
    try {
      const payload = await updateAgentGoal(goalEndpoint, activeGoal.goalId, {
        status,
        sessionId: activeGoal.sessionId,
        chatId: activeGoal.chatId,
        projectRoot: activeGoal.projectRoot,
      });
      onGoalChanged(payload.goal);
    } catch {
      setGoalActionError(t("goal.updateFailed"));
    } finally {
      setGoalActionBusy(false);
    }
  }
  const composer = (compact = false) => (
    <DraftComposer
      prediction={prediction}
      draftStore={composerDraftStore}
      draftScope={composerDraftScope}
      input={input}
      setInput={setInput}
      inputSuggestion={inputSuggestion}
      onInputActivity={onInputActivity}
      onDismissInputSuggestion={onDismissInputSuggestion}
      sending={composerSending}
      queueAllowed={queueAllowed}
      runningEnterAction={runningEnterAction}
      permission={permission}
      onSubmit={onSubmit}
      onQueue={onQueue}
      onSteerNow={onSteerNow}
      onStop={composerStop}
      stopDisabled={composerStopDisabled}
      onSwitchMode={onSwitchMode}
      agentMode={agentMode}
      onAgentModeChange={onAgentModeChange}
      subAgentRoute={subAgentRoute}
      onSubAgentRouteChange={onSubAgentRouteChange}
      subAgentRouteEndpoint={subAgentRouteEndpoint || resourceImageEndpoint}
      mainProvider={mainProvider || ""}
      savedProviderBaseUrls={savedProviderBaseUrls}
      planMode={planMode}
      onPlanModeChange={onPlanModeChange}
      onRemoveUnityCapture={onRemoveUnityCapture}
      commands={commands}
      actions={actions}
      onAction={onAction}
      compact={compact}
      questionPromptVisible={Boolean(questionDock && questionCardVisible)}
      disabledReason={disabledReason}
      submissionBlocked={approvalBlocksSubmission}
      attachments={attachments}
      onAttachFiles={onAttachFiles}
      onRemoveAttachment={onRemoveAttachment}
      contextUsage={contextUsage}
      developerOptionsEnabled={developerOptionsEnabled}
      providerLabel={providerLabel}
      model={model}
      providerReasoningEndpoint={providerReasoningEndpoint}
      providerReasoningCredentialFingerprint={providerReasoningCredentialFingerprint}
      providerReasoningLevel={providerReasoningLevel}
      onProviderReasoningActivated={onProviderReasoningActivated}
      onOpenModelSettings={onOpenModelSettings}
      goalEndpoint={goalEndpoint}
      activeGoal={activeGoal}
      projects={projects}
      onBindProject={onBindProject}
      focusInput={focusInput}
      onCancelReply={onCancelReply}
    />
  );
  const pendingQueueScrollRef = useRef<HTMLDivElement>(null);
  const previousQueueSizeRef = useRef(0);
  useEffect(() => {
    const list = pendingQueueScrollRef.current;
    if (list && queued.length > QUEUE_VISIBLE_ROWS && queued.length > previousQueueSizeRef.current) {
      list.scrollTop = list.scrollHeight;
    }
    previousQueueSizeRef.current = queued.length;
  }, [queued.length]);
  const pendingQueue = queued.length ? (
    <section className="mx-4 -mb-2 rounded-t-xl border border-b-0 border-border/70 bg-card pb-2" aria-label={t("chat.pendingQueue")} data-chat-pending-queue>
      <div
        ref={pendingQueueScrollRef}
        className="overflow-y-auto overscroll-contain focus-visible:outline focus-visible:outline-2 focus-visible:outline-ring"
        style={{ maxHeight: `${QUEUE_VISIBLE_ROWS * 2.25}rem` }}
        tabIndex={queued.length > QUEUE_VISIBLE_ROWS ? 0 : undefined}
        data-chat-pending-queue-scroll
      >
        {queued.map((turn) => (
          <PendingQueuedTurnCard
            key={turn.id}
            turn={turn}
            sending={composerSending}
            onEdit={onEditQueuedTurn}
            onRemove={onRemoveQueuedTurn}
            onSteer={onSteerQueuedTurn}
            onResume={queued.length === 1 ? onResumeQueue : undefined}
          />
        ))}
      </div>
      {queued.length > 1 && !composerSending && queued.every((turn) => !turn.queueTransition) ? (
        <div className="flex justify-end gap-1 px-2 pb-1 text-muted-foreground" data-chat-followup-controls>
        <Button type="button" variant="ghost" size="icon-sm" className="p-0" data-app-tooltip={t("chat.resumeFollowups")} aria-label={t("chat.resumeFollowups")} onClick={onResumeQueue} data-chat-resume-followups>
            <Play className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
        <Button type="button" variant="ghost" size="icon-sm" className="p-0" data-app-tooltip={t("chat.cancelFollowups")} aria-label={t("chat.cancelFollowups")} onClick={onCancelQueue} data-chat-cancel-followups>
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
        </div>
      ) : null}
    </section>
  ) : null;
  const hasLiveApproval = scopedPendingApprovals.some((approval) => {
    const owner = approval.taskContext;
    return isLiveTurn(turnOrigins.get(owner?.clientTurnId || "") || turnOrigins.get(owner?.turnId || ""));
  });
  const approvalCard = !pendingReplyQuestion && scopedPendingApprovals.length > 0 ? (
    <ScopedPendingApprovalCard
      approvals={scopedPendingApprovals}
      actions={approvalActions}
      disabled={sending}
      expandByDefault={hasLiveApproval}
      reveal={hasLiveApproval ? approvalReveal : null}
      onApprove={onApprove}
      onReject={onReject}
      onModifyApproval={onModifyApproval}
    />
  ) : null;
  const activeGoalBar = activeGoal ? (
    <div
      className="mb-2 flex min-h-10 flex-wrap items-center gap-x-2.5 gap-y-1 rounded-xl border border-border/80 bg-card/95 px-3 py-1.5 text-xs shadow-sm"
      data-chat-active-goal
    >
      <span className="inline-flex shrink-0 items-center gap-1 rounded-full bg-primary/10 px-2 py-0.5 text-2xs font-medium text-primary">
        <span aria-hidden="true">◎</span>
        <span>{t("goal.inProgress")}</span>
      </span>
      <span className="min-w-[9rem] flex-1 truncate font-medium text-foreground" data-app-tooltip={activeGoal.title || activeGoal.summary || activeGoal.goalId}>
        {activeGoal.title || activeGoal.summary || activeGoal.goalId}
      </span>
      <div className="ml-auto flex shrink-0 items-center gap-1">
        <span className="px-1 text-xs text-muted-foreground" data-chat-active-goal-elapsed>
          <GoalElapsed key={activeGoal.goalId} goal={activeGoal} />
        </span>
        {goalActionError ? <span className="text-xs text-destructive">{goalActionError}</span> : null}
        <Button
          type="button"
          variant="ghost"
          size="icon-sm" className="shrink-0"
          disabled={goalActionBusy}
          onClick={() => void setActiveGoalStatus(activeGoal.status === "paused" || activeGoal.status === "blocked" ? "active" : "paused")}
          aria-label={activeGoal.status === "paused" || activeGoal.status === "blocked" ? t("goal.resume") : t("goal.pause")}
          data-app-tooltip={activeGoal.status === "paused" || activeGoal.status === "blocked" ? t("goal.resume") : t("goal.pause")}
          data-chat-active-goal-toggle
        >
          {activeGoal.status === "paused" || activeGoal.status === "blocked" ? <Play className="h-3.5 w-3.5" /> : <Pause className="h-3.5 w-3.5" />}
        </Button>
        <Button
          type="button"
          variant="ghost"
          size="icon-sm" className="shrink-0"
          disabled={goalActionBusy}
          onClick={() => void setActiveGoalStatus("cancelled")}
          aria-label={t("goal.cancel")}
          data-app-tooltip={t("goal.cancel")}
          data-chat-active-goal-cancel
        >
          <X className="h-3.5 w-3.5" />
        </Button>
      </div>
    </div>
  ) : null;

  const visibleCompaction = chatCompactionStatusForDisplay(compaction, conversation);
  const hasHistory = conversation.length > 0;
  const forkBoundary = forkedFromChatId ? (
    <ChatForkBoundary parentId={forkedFromChatId} forkPointMessageId={forkPointMessageId} onOpenParent={onOpenChatById}
      parentTitle={lookupChatTitle?.(forkedFromChatId) || forkSourceTitle || forkedFromChatId} />
  ) : null;
  const firstOwnItem = forkBoundary ? conversationItems.findIndex((item) => !item.forkInherited) : -1;
  const pressureRatio = contextPressureRatio(visibleCompaction, selectedContextLimit);
  const showNewSessionReminder = pressureRatio === undefined && hasHistory && !conversationPending && !readOnlyHistory
    && visibleCompaction?.status === "applied"
    && (typeof visibleCompaction.afterTokens === "number" && Number.isFinite(visibleCompaction.afterTokens)
      && typeof visibleCompaction.contextLimit === "number" && Number.isFinite(visibleCompaction.contextLimit)
      && visibleCompaction.contextLimit > 0
      && (selectedContextLimit === undefined || selectedContextLimit <= visibleCompaction.contextLimit)
      && visibleCompaction.afterTokens > visibleCompaction.contextLimit / 2);
  return (
    <div className="relative flex min-h-0 flex-1 flex-col">
      {showNewSessionReminder && resourceChatId && visibleCompaction.generation ? (
        <NewSessionReminder key={`${resourceChatId}\n${visibleCompaction.generation}`} chatId={resourceChatId}
          generation={visibleCompaction.generation} />
      ) : null}
      {!hasHistory ? (
        <div className="flex min-h-0 flex-1 items-center justify-center overflow-auto p-5 md:p-8" data-empty-chat-content>
          <div className="w-full max-w-3xl">
            {forkBoundary}
            {conversationPending ? (
              <div role="status" data-chat-transcript-loading className="mx-auto max-w-2xl space-y-4 text-sm text-muted-foreground">
                <div className="flex items-center gap-2"><Loader2 className="h-4 w-4 animate-spin motion-reduce:animate-none" aria-hidden="true" />{conversationPendingMessage || t("common.loading")}</div>
                <div aria-hidden="true" className="space-y-3 motion-safe:animate-pulse"><div className="h-4 w-3/4 rounded bg-muted" /><div className="h-4 w-full rounded bg-muted" /><div className="h-4 w-1/2 rounded bg-muted" /></div>
              </div>
            ) : projectPromptTitle ? <h1 className="mb-5 text-center text-2xl font-semibold tracking-normal">{projectPromptTitle}</h1> : null}
            {handoffSendOpen ? (
              <div className="mb-3">
                <SessionHandoffSend
                  endpoint={sessionHandoffEndpoint}
                  sourceChatId={sessionHandoffSourceChatId}
                  targetChats={sessionHandoffTargetChats}
                  targetProjects={sessionHandoffTargetProjects}
                  open={handoffSendOpen}
                  onOpenChange={onHandoffSendOpenChange}
                  beforeSend={beforeHandoffSend}
                  onCreated={onHandoffCreated}
                />
              </div>
            ) : null}
            <div className="mb-3">
              <BackgroundGoalCatchUpCard
                deliveries={backgroundGoalDeliveries}
                providerWarnings={backgroundGoalProviderWarnings}
                onRendered={onBackgroundGoalCatchUpRendered}
                onProviderWarningsRendered={onBackgroundGoalProviderWarningsRendered}
                onDismiss={onBackgroundGoalCatchUpDismiss}
              />
            </div>
          </div>
        </div>
      ) : (
      <div className="relative min-h-0 flex-1">
        <ChatPositionRail
          markers={navigationMarkers} onLoadTurn={onLoadNavigationTurn} onPreviewTurn={onPreviewNavigationTurn}
          scrollContainerRef={historyScrollRef}
          onRevealTurn={id => Boolean(viewportRef.current?.scrollToMessage(id, "start"))}
          scopeKey={conversationRenderScope}
        />
        <div
          ref={setHistoryScrollNode}
          className="app-scrollbar h-full overflow-auto pl-7 pr-4 py-5 md:pl-8 md:pr-6 md:py-6"
          data-chat-history-scroll
          style={{ overflowAnchor: "none" }}
          tabIndex={0}
          onMouseUp={readOnlyHistory ? undefined : event => {
            if (event.button === 0) onConversationMouseUp();
          }}
          onScroll={(event) => onConversationScroll(event.currentTarget)}
          onWheel={(event) => {
            if (event.defaultPrevented || event.ctrlKey || event.shiftKey) return;
            const node = event.currentTarget;
            if (event.deltaY < 0 && node.scrollTop <= 0) onConversationScroll(node, "older");
            if (event.deltaY > 0 && node.scrollHeight - node.clientHeight - node.scrollTop < 1) onConversationScroll(node, "newer");
          }}
        >
          <div className="mx-auto max-w-3xl space-y-6">
          <BackgroundGoalCatchUpCard
            deliveries={backgroundGoalDeliveries}
            providerWarnings={backgroundGoalProviderWarnings}
            onRendered={readOnlyHistory ? undefined : onBackgroundGoalCatchUpRendered}
            onProviderWarningsRendered={readOnlyHistory ? undefined : onBackgroundGoalProviderWarningsRendered}
            onDismiss={onBackgroundGoalCatchUpDismiss}
          />
          {(() => {
            const shownStandaloneQuestionIds = new Set<string>();
            const renderInitialUserNode = (initialUser: Extract<ConversationItem, { type: "user" }>) => (
              <div data-chat-nav-anchor={conversationItemRenderKey(initialUser, conversationRenderScope, conversationItemKeyOccurrences)} data-conversation-item-id={initialUser.id} data-turn-initial-user>
                <ConversationCard
                  item={initialUser}
                  onOpenChatById={onOpenChatById}
                  lookupChatTitle={lookupChatTitle}
                  attachmentPayloads={attachmentPayloads}
                  canRetry={!initialUser.forkInherited && !sending && queued.length === 0 && initialUser.id === latestRetryableItemId}
                  canEdit={!initialUser.forkInherited && initialUser.id === latestEditableUserItemId}
                  editing={!initialUser.forkInherited && editingItemId === initialUser.id}
                  editingText={editingText}
                  editSaveDisabledReason={editSaveDisabledReason || (sending || queued.length > 0 ? t("chat.cannotActionWhileRunning") : "")}
                  editingAttachments={editingAttachments}
                  onEditTextChange={onEditItemChangeText}
                  onEditAttachmentRemove={onEditItemRemoveAttachment}
                  onCopyItem={onCopyItem}
                  onRetryItem={onRetryItem}
                  onEditItem={onEditItem}
                  onEditItemSave={onEditItemSave}
                  onEditItemCancel={onEditItemCancel}
                />
              </div>
            );
            const buildRoundSharedProcess = (round: ChatProcessRound, managedByContainer: boolean) => {
              const live = round.last.type === "streaming" && runtimeTurnActivityStatus(runtimeRuns,
                round.last.sessionId || runtimeSessionId, round.last.clientTurnId) !== false;
              const open = live || Boolean(expandedProcesses[round.key]);
              const waiting = round.last.type === "agent" && Boolean(automaticTurnWaitStage(round.last.response, subAgentTasks || [], runtimeRuns));
              let shared = sharedRounds.get(round);
              if (!shared || shared.header.open !== open || shared.header.live !== live
                || shared.header.waiting !== waiting || shared.header.managedByContainer !== managedByContainer) {
                const key = round.key;
                const header: SharedTurnProcess = {
                  first: true, last: false, live, open, waiting, failures: round.failures, elapsedSeconds: round.elapsedSeconds,
                  liveStartedAt: live ? round.liveStartedAt : undefined, managedByContainer,
                  onOpenChange: nextOpen => setExpandedProcesses(current => ({ ...current, [key]: nextOpen })),
                };
                shared = {header, segments: round.members.map((item, segmentIndex) => ({
                  ...header, first: item === round.first, last: item === round.last, segmentIndex, segmentCount: round.members.length,
                }))};
                sharedRounds.set(round, shared);
              }
              return shared;
            };
            const renderConversationEntry = (
              item: ConversationItem,
              itemIndex: number,
              options?: {
                roundSharedProcess?: SharedTurnProcess;
                suppressInitialUser?: boolean;
                suppressTopBoundaries?: boolean;
              },
            ) => {
              const questionAlreadyShown = item.type === "question_answer" && Boolean(item.question)
                && !questionOwnership.shouldRenderStandalonePrompt(item.questionId, shownStandaloneQuestionIds);
              if (item.type === "question_answer" && item.question && item.selectedOptionId !== "skip" && !questionAlreadyShown) {
                shownStandaloneQuestionIds.add(item.questionId);
              }
              const roundStartedAt = options?.suppressTopBoundaries ? undefined : roundDateSeparators.get(item);
              const round = processRounds.get(item);
              const taskId = taskProjection.taskIdByItem.get(item);
              const previous = conversationItems[itemIndex - 1];
              const taskContinuation = !options?.roundSharedProcess && previous && taskProjection.taskIdByItem.get(previous) === taskId;
              const renderKey = conversationItemRenderKey(item, conversationRenderScope, conversationItemKeyOccurrences);
              if (item.type === "handoff_card") {
                return (
                  <div key={renderKey} data-chat-nav-anchor={renderKey} data-conversation-item-id={item.id} data-chat-viewport-mounted
                    data-deep-link-highlight={deepLinkHighlight?.chatId === sessionHandoffSourceChatId && deepLinkHighlight.messageId === item.id || undefined} data-fork-inherited={item.forkInherited || undefined}
                    data-initial-handoff={item.initialHandoff || undefined}
                    className={deepLinkHighlight?.chatId === sessionHandoffSourceChatId && deepLinkHighlight.messageId === item.id ? "rounded-md ring-2 ring-accent ring-offset-2 ring-offset-background" : undefined}
                    {...historyInteraction}>
                    {!options?.suppressTopBoundaries && itemIndex === firstOwnItem ? forkBoundary : null}
                    {roundStartedAt !== undefined ? <MessageDateSeparator timestamp={roundStartedAt} /> : null}
                    <SessionHandoffCard
                      readOnly={readOnlyHistory || item.forkInherited || item.initialHandoff}
                      initialSource={item.initialHandoff ? item.handoffSource ?? "harness" : undefined}
                      onOpenSource={onOpenChatById}
                      handoff={{
                        id: item.handoffId,
                        status: item.status || "pending_review",
                        kind: item.kind,
                        source_chat_id: item.sourceChatId || "",
                        target_chat_id: item.targetChatId || "",
                        source_revision: item.sourceRevision || 0,
                        target_revision: item.targetRevision || 0,
                        revision: 0,
                        payloadDigest: item.payloadDigest,
                        summary: typeof item.summary?.goal === "string" ? item.summary.goal : undefined,
                      }}
                      onAccept={() => onAcceptHandoff?.(item.handoffId)}
                      onDismiss={() => onDismissHandoff?.(item.handoffId)}
                      onPause={() => onPauseHandoff?.(item.handoffId)}
                      onResume={() => onResumeHandoff?.(item.handoffId)}
                      onReply={(text) => onReplyHandoff?.(item.handoffId, text)}
                      busy={handoffBusyId === item.handoffId}
                    />
                  </div>
                );
              }
              const liveAgent = !item.forkInherited && item.type === "agent" && isLiveTurn(item);
              const approval = !readOnlyHistory && liveAgent ? pendingApprovalForResponse(item.response) : null;
              const turnId = item.type === "agent" ? item.response.clientTurnId : item.type === "streaming" ? item.clientTurnId : "";
              const turnSessionId = runtimeSessionId || (item.type === "agent" ? item.response.sessionId || item.response.session_id : "");
              const runtimeActive = turnId && turnSessionId ? runtimeTurnActivityStatus(runtimeRuns, turnSessionId, turnId) : undefined;
              const questionRuntime = isExternalRuntimeStream(item)
                ? projectedAgentQuestions.find((question) => question.blocking !== false
                  && question.runtimeContinuation?.clientTurnId === turnId
                  && (question.runtimeContinuation?.sessionId || question.sessionId) === turnSessionId)
                : undefined;
              // While another request is working, a queued answer has no activity of its own to render.
              if (item.type === "streaming" && !item.turnId && questionRuntime?.runtimeContinuation?.status === "queued"
                && !item.phase && !item.text && !item.timeline?.length
                && (sending || runtimeRuns.some((run) => run.sessionId === turnSessionId
                  && run.clientTurnId !== turnId && run.startedAt && isActiveRuntimeRunStatus(run.status)))) return null;
              const itemRuntimeActive = item.type === "streaming" && !isExternalRuntimeStream(item) ? undefined
                : runtimeActive ?? (questionRuntime && questionContinuationDisplay(questionRuntime) === "active");
              const automaticWait = item.type === "agent" ? automaticTurnWaitStage(item.response, subAgentTasks || [], runtimeRuns) : null;
              const sharedProcess = options?.roundSharedProcess ?? (round ? buildRoundSharedProcess(round, false)
                .segments[round.members.indexOf(item as ChatProcessRound["members"][number])] : undefined);
              const questionPreparing = questionRuntime
                && (runtimeActive === undefined || questionRuntime.runtimeContinuation?.status === "queued");
              const initialUser = !options?.suppressInitialUser && turnId ? steeringProjection.initialUsersByTurnId.get(turnId) : undefined;
              const initialNode = initialUser ? renderInitialUserNode(initialUser) : undefined;
              const capturedOperation = !item.forkInherited && item.type === "agent"
                ? matchPathToSkillRuntimeOperation(item.response, runtimeRuns)
                : null;
              const forkOwnerTurnId = item.type === "agent" ? turnId || item.response.turnId || item.response.turn_id : undefined;
              const turnPendingQuestionId = item.type === "streaming"
                ? pendingQuestionPrompts.find((question) => (
                  (question.originClientTurnId && question.originClientTurnId === item.clientTurnId)
                  || (question.originTurnId && item.turnId && question.originTurnId === item.turnId)
                ))?.questionId
                : undefined;
              return (
                <div key={renderKey} data-chat-viewport-mounted
                  data-chat-nav-anchor={renderKey} data-conversation-item-id={item.id}
                  data-deep-link-highlight={deepLinkHighlight?.chatId === sessionHandoffSourceChatId && deepLinkHighlight.messageId === item.id || undefined}
                  data-fork-inherited={item.forkInherited || undefined}
                  {...historyInteraction}
                  tabIndex={item.type === "agent" ? -1 : undefined}
                  className={`${item.type === "agent" ? "rounded-md focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-ring" : ""} ${deepLinkHighlight?.chatId === sessionHandoffSourceChatId && deepLinkHighlight.messageId === item.id ? "rounded-md ring-2 ring-accent ring-offset-2 ring-offset-background" : ""}` || undefined}
                  data-chat-task={taskId} data-chat-task-continuation={taskContinuation || undefined}
                  style={taskContinuation ? { marginTop: "0.75rem" } : undefined}>
                  {!options?.suppressTopBoundaries && itemIndex === firstOwnItem ? forkBoundary : null}
                  {roundStartedAt !== undefined ? <MessageDateSeparator timestamp={roundStartedAt} /> : null}
                  <ConversationCard
                    item={item}
                    developerOptionsEnabled={developerOptionsEnabled}
                    sharedProcess={sharedProcess}
                    historyTimelinePage={readOnlyHistory ? undefined : historyTimelinePageFor?.(item)}
                    timelineQuestions={turnId ? steeringProjection.questionMessages.get(turnId) : undefined}
                    activeSubAgentEvents={activeSubAgentEvents}
                    automaticWait={automaticWait}
                    retiredLoopPause={item.type === "agent" && Boolean(turnId) && retiredLoopPauses.has(turnId)}
                    onOpenSubAgent={onOpenSubAgent}
                    runtimeActive={itemRuntimeActive}
                    questionAlreadyShown={questionAlreadyShown}
                    suppressedQuestionNoticeIds={questionOwnership.suppressedNoticeQuestionIds}
                    streamingStatus={item.type === "streaming" ? {
                      preparing: Boolean(questionPreparing),
                      suppressed: questionOwnership.shouldSuppressStreamingHeartbeat(turnPendingQuestionId),
                    } : undefined}
                    pendingQuestions={item.forkInherited ? undefined : pendingQuestionsByOrigin.get(item)}
                    inlineActionQuestionIds={inlineActionQuestionIds}
                    renderQuestionEntry={renderQuestionEntry}
                    onOpenChatById={onOpenChatById}
                    lookupChatTitle={lookupChatTitle}
                    interleavedUserMessages={item.type === "agent" || item.type === "streaming" ? steeringProjection.messagesByTurn.get(item) : undefined}
                    steeringNavAnchorKeys={steeringAnchorsByOwner.get(renderKey)}
                    steeringRevealSequence={steeringReveal?.ownerKey === renderKey ? steeringReveal.sequence : undefined}
                    initialUserContent={initialNode}
                    chatResourceImageContext={!readOnlyHistory && resourceImageEndpoint && resourceChatId && resourceProjectPath ? {
                      endpoint: resourceImageEndpoint,
                      chatId: resourceChatId,
                      projectPath: resourceProjectPath,
                    } : undefined}
                    attachmentPayloads={attachmentPayloads}
                    approval={approval}
                    hidePendingApproval={!liveAgent}
                    approvalAction={approval ? approvalActions[approval.id] : undefined}
                    approvalRuns={runtimeRuns}
                    canRetry={!item.forkInherited && !sending && queued.length === 0 && item.id === latestRetryableItemId}
                    canEdit={!item.forkInherited && item.id === latestEditableUserItemId}
                    editing={!item.forkInherited && editingItemId === item.id}
                    editingText={editingText}
                    editSaveDisabledReason={editSaveDisabledReason || (sending || queued.length > 0 ? t("chat.cannotActionWhileRunning") : "")}
                    editingAttachments={editingAttachments}
                    onEditTextChange={onEditItemChangeText}
                    onEditAttachmentRemove={onEditItemRemoveAttachment}
                    onCopyItem={onCopyItem}
                    onForkItem={item.type === "agent" && (!forkOwnerTurnId || turnOrigins.get(forkOwnerTurnId) === item) ? onForkItem : undefined}
                    onRetryItem={onRetryItem}
                    onEditItem={onEditItem}
                    onEditItemSave={onEditItemSave}
                    onEditItemCancel={onEditItemCancel}
                    onApprove={onApprove}
                    onReject={onReject}
                    onModifyApproval={onModifyApproval}
                    onOpenDoctor={onOpenDoctor}
                    saveOperationSummary={capturedOperation?.summary}
                    saveOperationTool={capturedOperation?.tool}
                    onSaveOperationAsSkill={onSaveOperationAsSkill}
                  />
                </div>
              );
            };
            const blockElements = layoutBlocks.map((block) => {
              if (block.type === "item") {
                return renderConversationEntry(block.item, block.index);
              }
              const firstEntry = block.entries[0];
              const firstRoundStartedAt = roundDateSeparators.get(firstEntry.item);
              const shared = buildRoundSharedProcess(block.round, true);
              const roundHeaderProcess = shared.header;
              const firstTurnId = block.round.first.type === "agent"
                ? block.round.first.response.clientTurnId
                : block.round.first.clientTurnId;
              const firstInitialUser = firstTurnId ? steeringProjection.initialUsersByTurnId.get(firstTurnId) : undefined;
              return (
                <section
                  key={`round:${conversationRenderScope}:${block.round.key}`}
                  data-chat-process-round={block.round.key}
                  data-chat-process-round-open={roundHeaderProcess.open || undefined}
                  className="space-y-3"
                >
                  {firstEntry.index === firstOwnItem ? forkBoundary : null}
                  {firstRoundStartedAt !== undefined ? <MessageDateSeparator timestamp={firstRoundStartedAt} /> : null}
                  {firstInitialUser ? renderInitialUserNode(firstInitialUser) : null}
                  <SharedTurnProcessHeader process={roundHeaderProcess} />
                  <div className="space-y-3" data-chat-process-round-rail>
                    {block.entries.map((entry, entryPos) => renderConversationEntry(entry.item, entry.index, {
                      roundSharedProcess: entry.segmentIndex !== undefined
                        ? shared.segments[entry.segmentIndex] : undefined,
                      suppressInitialUser: entryPos === 0,
                      suppressTopBoundaries: entryPos === 0,
                    }))}
                  </div>
                </section>
              );
            });
            const rows = blockElements.flatMap((element, index) => {
              if (!element) return [];
              const block = layoutBlocks[index];
              const items = block.type === "item" ? [block.item] : block.entries.map(({ item }) => item);
              const messageIds = items.flatMap(item => {
                if (item.type !== "agent" && item.type !== "streaming") return [item.id];
                const turnId = item.type === "agent" ? item.response.clientTurnId : item.clientTurnId;
                const initial = turnId && steeringProjection.initialUsersByTurnId.get(turnId);
                const steering = steeringProjection.messagesByTurn.get(item) ?? [];
                const questions = turnId ? steeringProjection.questionMessages.get(turnId) ?? [] : [];
                return [item.id, ...(initial ? [initial.id] : []), ...steering.map(message => message.id),
                  ...questions.filter(message => message.kind === "answer").map(message => message.answer.id)];
              });
              return [{ key: String(element.key), element, messageIds }];
            });
            return historyScroller ? <ChatTranscriptViewport key={conversationRenderScope} ref={viewportRef}
              rows={rows} scroller={historyScroller} /> : null;
          })()}
            {firstOwnItem < 0 ? forkBoundary : null}
            <div ref={conversationEndRef} />
          </div>
        </div>
      </div>
      )}
      {hasHistory ? (
        <div className="flex h-9 shrink-0 items-end justify-end px-5 md:px-7">
          {showScrollToBottom ? (
            <Button
              type="button"
              variant="outline"
              size="icon-sm" className="rounded-full bg-workspace text-muted-foreground"
              aria-label={t("chat.scrollToBottom")}
              data-app-tooltip={t("chat.scrollToBottom")}
              onClick={onScrollToBottom}
              data-chat-scroll-to-bottom
            >
              <ArrowDown className="h-4 w-4" />
            </Button>
          ) : null}
        </div>
      ) : null}
      <div className="shrink-0 bg-workspace/95 px-4 pb-4 pt-2 md:px-6 md:pb-5 md:pt-2" data-chat-composer-dock data-chat-composer-has-queue={queued.length ? "" : undefined}>
        <div className="mx-auto max-w-3xl">
          {handoffSourceChatId && (
            <div className="mb-2 text-xs text-muted-foreground" data-chat-handoff-source>
              <ChatMarkdown text={`[${t("compact.handoffSource")}](${chatDeepLink(handoffSourceChatId)})`} />
            </div>
          )}
          {pressureRatio !== undefined && !readOnlyHistory && (
            <div role="status" className="mb-2 space-y-2 rounded-lg border border-border bg-muted/45 px-3 py-2 text-sm" data-context-pressure>
              <p className="flex items-center gap-2 font-medium">
                <AlertTriangle className="h-4 w-4 shrink-0 text-accent" aria-hidden="true" />
                {t("compact.contextPressureTitle", { percent: Math.floor(pressureRatio * 100) })}
              </p>
              <p className="text-xs text-muted-foreground">{t(pressureRatio >= 0.95 ? "compact.contextSendLimit" : "compact.contextPressureDescription")}</p>
              <div className="flex flex-wrap gap-2">
                <button type="button" className="rounded-md px-2 py-1 text-xs hover:bg-muted" onClick={onRetryCompaction}>{t("compact.manualAction")}</button>
                <button type="button" className="rounded-md px-2 py-1 text-xs hover:bg-muted" onClick={onOpenModelSettings}>{t("compact.largerWindow")}</button>
                <button type="button" className="rounded-md px-2 py-1 text-xs hover:bg-muted" onClick={onNewConversationWithHandoff}>{t("compact.newWithHumanHandoff")}</button>
              </div>
            </div>
          )}
            {replyBanner}
            <CompactionStatus state={pressureRatio !== undefined && visibleCompaction?.status === "suppressed" ? undefined : visibleCompaction} onCancel={onCancelCompaction} onRetry={onRetryCompaction} />
            {hasHistory && handoffSendOpen ? (
              <div className="mb-2">
                <SessionHandoffSend
                  endpoint={sessionHandoffEndpoint}
                  sourceChatId={sessionHandoffSourceChatId}
                  targetChats={sessionHandoffTargetChats}
                  targetProjects={sessionHandoffTargetProjects}
                  open={handoffSendOpen}
                  onOpenChange={onHandoffSendOpenChange}
                  beforeSend={beforeHandoffSend}
                  onCreated={onHandoffCreated}
                />
              </div>
            ) : null}
            <ChatForkCheckpointNotice endpoint={resourceImageEndpoint} projectPath={resourceProjectPath}
              checkpointId={forkCheckpointId} runtimeRuns={runtimeRuns} />
            {activeGoalBar}
            {questionDock}
            {pendingQueue}
            {approvalCard}
            {composer(hasHistory)}
        </div>
      </div>
    </div>
  );
}

function CompactionStatus({ state, onCancel, onRetry }: {
  state?: ChatCompactionState;
  onCancel?: () => void;
  onRetry?: () => void;
}) {
  const { t } = useTranslation();
  if (!state || state.status === "idle" || state.status === "applied") {
    return null;
  }
  const active = state.status === "ready" || state.status === "compacting";
  const label =
    state.status === "prefire"
      ? t("compact.prefire")
      : state.status === "ready"
      ? t("compact.preparing")
      : state.status === "compacting"
        ? t("compact.running")
        : state.status === "failed"
          ? t("compact.failed")
          : state.status === "cancelled"
            ? t("compact.cancelled")
            : t("compact.suppressed");
  return (
    <div
      className="mb-3 flex items-center gap-2 rounded-lg border border-border bg-muted/45 px-3 py-2 text-xs text-muted-foreground"
      data-context-compaction-status={state.status}
      role={state.status === "failed" ? "alert" : "status"}
    >
      {active ? <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-primary" /> : <AlertTriangle className="h-3.5 w-3.5 shrink-0" />}
      <span className="min-w-0 flex-1">{label}</span>
      {state.status === "compacting" && onCancel ? (
        <button
          type="button"
          className="inline-flex h-7 items-center gap-1 rounded-md px-2 text-xs hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          onClick={onCancel}
          data-context-compaction-cancel
        >
          <X className="h-3.5 w-3.5" />
          {t("compact.cancel")}
        </button>
      ) : null}
      {state.status === "failed" && state.trigger === "manual" && onRetry ? (
        <button type="button" className="h-7 rounded-md px-2 text-xs hover:bg-muted" onClick={onRetry}>
          {t("doctor.retry")}
        </button>
      ) : null}
    </div>
  );
}
