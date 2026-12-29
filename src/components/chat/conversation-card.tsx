import { chatModelName } from "../../lib/chat-model-name";
import {
  AlertTriangle,
  Brain,
  Code2,
  Check,
  ChevronRight,
  ExternalLink,
  FilePlus2,
  GitFork,
  Loader2,
  Pencil,
  SkipForward,
  RotateCcw,
  X,
} from "lucide-react";
import { createContext, memo, useCallback, useContext, useEffect, useId, useMemo, useRef, useState, useSyncExternalStore, type ComponentProps, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import type { HistoryTimelinePage } from "../../hooks/use-chat-history-timeline";
import i18n, { SUPPORTED_LOCALES } from "../../i18n";
import type { AgentApproval, AgentQuestion, AgentRuntimeResponse, AgentRuntimeRun } from "../../lib/api";
import { resolveAttachmentPayloadReferences, type AttachmentPayloadVault } from "../../lib/attachment-payloads";
import { buildTimelinePresentation, responseWithItemTimeline, chatRunErrorKey, isFinalAssistantTimelineEvent, materializeRuntimeTimeline, mergeRuntimeTimelines, projectRuntimeResponseForDisplay, publicFinalDialogue, runtimePendingQuestionId, streamingProjection, toolOperationDisplayKey } from "../../lib/chat-timeline-presentation";
import { agentRelaySource, displayedUserMessageText, goalTriggerFromLegacy } from "../../lib/chat-relay-presentation";
import type { ApprovalActionState, ChatAttachment, ConversationItem } from "../../lib/chat-types";
import { isSelectedTextAttachment } from "../../lib/chat-types";
import { elapsedSecondsSince, providerWaitingWindow, visibleParts, type AgentRuntimePhase } from "../../lib/chat-streaming";
import { copyableAgentDialogueText, formatPayload, includesQuestionText, isStoppedRuntimeResponse } from "../../lib/conversation-utils";
import { projectVisionFailureNotice } from "../../lib/vision-failure-notice";
import { hasEndedTurn, isActiveRuntimeRunStatus, isInterruptedRuntimeTurn, isWaitingForSubAgent } from "../../lib/runtime-run-status";
import type { PathToSkillOperationSummary } from "../../lib/path-to-skill-context";
import { cn, formatCount } from "../../lib/utils";
import { assistantReplyTimestamp, formatLocalMessageTime, formatMessageDateSeparator, parseMessageTimestamp } from "../../lib/message-time";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";
import { MessageCopyButton } from "./message-copy-button";
import { ChatImagePreview } from "../../features/chat/media/chat-image-preview";
import { DataLine } from "../ui/data-line";
import { OutputBlock } from "../ui/output-block";
import { ChatMarkdown } from "./chat-markdown";
import { ChatResourceImageContext } from "../../features/chat/media/chat-resource-image";
import { capturePreviewsForQuestion } from "../../features/chat/questions/capture-previews";
import { VisualReviewEvidence } from "../../features/chat/questions/visual-review-evidence";
import { stripVisualReviewNotice } from "../../lib/visual-review";
import { ChatToolDetail, ToolDiagnosticsContext } from "./chat-tool-detail";
import { concreteTitle, activityIcon, activityIcons } from "./tool-activity-summary";
import { UserActionSummaryDetails } from "./agent-question-card";
import { ChatDeepLink } from "./chat-deep-link";
import { chatDeepLink } from "../../lib/chat-deep-link";
import { ComposerToolLabel } from "./composer-tool-label";
import type { TimelineQuestionMessage } from "../../lib/chat-steering-projection";
import type { ChatResourceImageScope } from "../../features/chat/media/load-chat-resource-image";
import { AttachmentStrip } from "./composer";
import { RunRow, SharedTurnProcessHeader, TimelineApprovalRuns, buildAgentTimelineRows, buildDurableTimelineRows, type SharedTurnProcess } from "./conversation-timeline";
import { LiveReasoningBlock } from "./reasoning-block";
import { useRuntimeTurnValue } from "../../lib/live-chat-turn";

const UNFINISHED_TURN_STATES = new Set([
  "parked", "paused", "blocked", "waiting_user", "needs_user_action", "pending_approval", "awaiting_approval",
  "pending_verification", "context_compaction_required", "output_length_limit",
]);

type AgentRowOptions = Parameters<typeof buildAgentTimelineRows>[0];
const SettledTimelineRows = memo(function SettledTimelineRows(options: AgentRowOptions) {
  return <>{buildAgentTimelineRows(options)}</>;
});

const EMPTY_STEERING: Extract<ConversationItem, { type: "user" }>[] = [];

type CardProps = ComponentProps<typeof ConversationCardView>;
const SteeringTitleLookup = createContext<CardProps["lookupChatTitle"]>(undefined);

export function ConversationCard(props: CardProps) {
  const page = props.historyTimelinePage;
  return page ? <HistoricalConversationCard key={page.key} {...props} historyTimelinePage={page} />
    : <ConversationCardView {...props} />;
}

function HistoricalConversationCard(props: CardProps & { historyTimelinePage: HistoryTimelinePage }) {
  const page = props.historyTimelinePage;
  const [localOpen, setLocalOpen] = useState<boolean>();
  const processOpen = props.processOpen ?? localOpen;
  const setOpen = props.sharedProcess?.onOpenChange ?? props.onProcessOpenChange ?? setLocalOpen;
  const open = props.sharedProcess?.open ?? Boolean(props.runtimeActive || props.waitingForUser || props.approval || props.automaticWait
    || (processOpen ?? (props.item.type === "agent" && isStoppedRuntimeResponse(props.item.response))));
  useEffect(() => {
    if (props.steeringRevealSequence !== undefined && !page.complete) setOpen(true);
  }, [props.steeringRevealSequence, page.key]);
  const version = useSyncExternalStore(page.subscribe, page.getVersion, page.getVersion);
  useEffect(() => {
    if (open) page.loadFirst();
  }, [open, page.key]);
  const item = useMemo(() => open ? page.project(props.item) : props.item, [open, props.item, page, version]);
  return <ConversationCardView {...props} item={item.type === "agent" ? item : props.item}
    processOpen={processOpen} onProcessOpenChange={setOpen} historyOpen={open} />;
}

// This marker observes the existing history viewport. Only the viewport controls scroll position.
function TimelineContinuation({ page }: { page: HistoryTimelinePage }) {
  const { t } = useTranslation();
  const marker = useRef<HTMLDivElement>(null);
  const { loading, failed, complete } = page;
  useEffect(() => {
    const target = marker.current;
    if (!target || loading || failed || complete) return;
    const observer = new IntersectionObserver(entries => {
      if (target.isConnected && !page.failed && entries.some(entry => entry.isIntersecting)) page.loadMore();
    }, { root: target.closest("[data-chat-history-scroll]"), rootMargin: "240px 0px" });
    observer.observe(target);
    return () => observer.disconnect();
  }, [page, loading, failed, complete, page.getVersion()]);
  if (failed) return <Button type="button" variant="ghost" size="sm" onClick={page.loadMore}>
    {t("chat.retryProcessHistory")}
  </Button>;
  return complete ? null : <div ref={marker} className="min-h-px text-xs text-muted-foreground" role="status">
    {loading && t("common.loading")}
  </div>;
}

function ConversationCardView({
  item: displayItem,
  developerOptionsEnabled = false,
  onInspectRequests,
  interleavedUserMessages = EMPTY_STEERING,
  steeringNavAnchorKeys,
  initialUserContent,
  sharedProcess,
  childThreads,
  historyTimelinePage,
  processOpen,
  onProcessOpenChange,
  historyOpen,
  activeSubAgentEvents,
  automaticWait,
  timelineQuestions,
  retiredLoopPause,
  userMessageAuthor,
  agentReplySupplement,
  agentPauseSupplement,
  agentProcessSupplement,
  compactAgentReply = false,
  onOpenSubAgent,
  chatResourceImageContext,
  attachmentPayloads,
  approval,
  approvalAction,
  approvalRuns,
  canRetry,
  canEdit,
  editing,
  editingText,
  editSaveDisabledReason,
  editingAttachments,
  onEditTextChange,
  onEditAttachmentRemove,
  onEditItemSave,
  onEditItemCancel,
  onCopyItem,
  onForkItem,
  onRetryItem,
  onEditItem,
  onModifyApproval,
  onOpenDoctor,
  saveOperationSummary,
  saveOperationTool,
  onSaveOperationAsSkill,
  onRequestVisualReview,
  questionAlreadyShown,
  suppressedQuestionNoticeIds,
  streamingStatus,
  deferPendingQuestionCards = false,
  waitingForUser = false,
  hidePendingApproval = false,
  pendingQuestions = [],
  inlineActionQuestionIds,
  renderQuestionEntry,
  onOpenChatById,
  lookupChatTitle,
  runtimeActive,
}: {
  item: Exclude<ConversationItem, { type: "handoff_card" }>;
  developerOptionsEnabled?: boolean;
  onInspectRequests?: () => void;
  interleavedUserMessages?: Extract<ConversationItem, { type: "user" }>[];
  steeringNavAnchorKeys?: ReadonlyMap<string, string>;
  steeringRevealSequence?: number;
  initialUserContent?: ReactNode;
  sharedProcess?: SharedTurnProcess;
  childThreads?: ReadonlyMap<string, string>;
  historyTimelinePage?: HistoryTimelinePage;
  processOpen?: boolean;
  onProcessOpenChange?: (open: boolean) => void;
  historyOpen?: boolean;
  activeSubAgentEvents?: ReadonlyMap<string, string>;
  automaticWait?: import("../../lib/runtime-run-status").AutomaticWaitStage | null;
  timelineQuestions?: TimelineQuestionMessage[];
  retiredLoopPause?: boolean;
  userMessageAuthor?: string;
  agentReplySupplement?: ReactNode;
  agentPauseSupplement?: ReactNode;
  agentProcessSupplement?: ReactNode;
  compactAgentReply?: boolean;
  onOpenSubAgent?: (taskId: string) => void;
  chatResourceImageContext?: Pick<ChatResourceImageScope, "endpoint" | "chatId" | "projectPath">;
  attachmentPayloads?: AttachmentPayloadVault;
  approval?: AgentApproval | null;
  hidePendingApproval?: boolean;
  approvalAction?: ApprovalActionState;
  approvalRuns?: readonly AgentRuntimeRun[];
  editing?: boolean;
  editingText?: string;
  editSaveDisabledReason?: string;
  editingAttachments?: ChatAttachment[];
  onEditTextChange?: (value: string) => void;
  onEditAttachmentRemove?: (attachmentId: string) => void;
  onEditItemSave?: () => void;
  onEditItemCancel?: () => void;
  canRetry?: boolean;
  canEdit?: boolean;
  onCopyItem?: (item: ConversationItem) => Promise<boolean>;
  onForkItem?: (itemId: string) => void;
  onRetryItem?: (itemId: string) => void;
  onEditItem?: (itemId: string) => void;
  onApprove?: (approvalId: string) => void;
  onReject?: (approvalId: string) => void;
  onModifyApproval?: (approval: AgentApproval, revisionReason?: string, denyReasonCode?: string) => void;
  onOpenDoctor?: () => void;
  saveOperationSummary?: PathToSkillOperationSummary;
  saveOperationTool?: string;
  onSaveOperationAsSkill?: (summary: PathToSkillOperationSummary) => void;
  onRequestVisualReview?: (message: string) => Promise<boolean>;
  questionAlreadyShown?: boolean;
  suppressedQuestionNoticeIds?: ReadonlySet<string>;
  streamingStatus?: { nowMs?: number; preparing?: boolean; suppressed?: boolean; waitingForUser?: boolean };
  deferPendingQuestionCards?: boolean;
  waitingForUser?: boolean;
  pendingQuestions?: AgentQuestion[];
  inlineActionQuestionIds?: ReadonlySet<string>;
  renderQuestionEntry?: (question: AgentQuestion, showPrompt: boolean) => ReactNode;
  /** Opens another conversation in this project scope by chat id. */
  onOpenChatById?: (chatId: string) => void;
  lookupChatTitle?: (chatId: string) => string | undefined;
  /** Exact session/CID activity from the current runtime ledger, when available. */
  runtimeActive?: boolean;
}) {
  // A question can move from a standalone card into the current reply as it
  // arrives. Otherwise only the text block needs to subscribe to new tokens.
  const projection = streamingProjection(displayItem);
  const sourceItem = projection?.source ?? displayItem;
  const inlineQuestions = pendingQuestions.length > 0 || sourceItem.id.startsWith("question-continuation:");
  const liveTimeline = useRuntimeTurnValue(sourceItem, current => current.type === "streaming" ? current.timeline : undefined);
  const timeline = useMemo(() => projection ? mergeRuntimeTimelines(liveTimeline ?? [], projection.lifecycle) : liveTimeline,
    [liveTimeline, projection]);
  const questionText = useRuntimeTurnValue(sourceItem, current =>
    inlineQuestions && current.type === "streaming" ? current.text : undefined);
  const item = sourceItem.type === "streaming"
    ? { ...sourceItem, timeline, text: questionText ?? sourceItem.text } : sourceItem;
  const { t, i18n } = useTranslation();
  const agentItem = item.type === "agent" ? item : undefined;
  const response = useMemo(() => {
    if (!agentItem) return undefined;
    const source = responseWithItemTimeline(agentItem);
    const notice = source.plan.visualReview?.notice;
    if (!notice?.trim()) return projectRuntimeResponseForDisplay(source, t, retiredLoopPause);
    let strippedFinalEvent = false;
    const withoutNotice = {
      ...source,
      plan: {
        ...source.plan,
        reply: stripVisualReviewNotice(source.plan.reply, notice),
        publicMessages: source.plan.publicMessages?.map(message => ({
          ...message,
          text: message.phase === "final_answer" ? stripVisualReviewNotice(message.text, notice) : message.text,
        })),
      },
      timeline: source.timeline?.map(event => {
        if (strippedFinalEvent || event.kind !== "assistant" || event.payload?.phase !== "final_answer") return event;
        strippedFinalEvent = true;
        return { ...event, payload: { ...event.payload, summary: stripVisualReviewNotice(event.payload.summary, notice) } };
      }),
    };
    return projectRuntimeResponseForDisplay(withoutNotice, t, retiredLoopPause);
  }, [agentItem, t, retiredLoopPause]);
  const streamTimeline = item.type === "streaming" ? item.timeline : undefined;
  const durableTimeline = useMemo(() => response ? materializeRuntimeTimeline(response) : streamTimeline, [response, streamTimeline]);
  const presentation = useMemo(() => durableTimeline && buildTimelinePresentation(durableTimeline), [durableTimeline]);
  const copyableReply = useMemo(() => response ? copyableAgentDialogueText(response) : "", [response]);
  const pendingQuestionId = response ? runtimePendingQuestionId(response) : undefined;
  const ownsQuestionCard = Boolean(pendingQuestionId && (
    suppressedQuestionNoticeIds?.has(pendingQuestionId)
    || pendingQuestions.some((question) => question.questionId === pendingQuestionId && inlineActionQuestionIds?.has(question.questionId))
  ));
  const showsQuestionHistory = Boolean(pendingQuestionId && timelineQuestions?.some(
    ({ kind, answer }) => kind === "ask" && answer.questionId === pendingQuestionId,
  ));
  const rowResponse = useMemo(() => response && (ownsQuestionCard || showsQuestionHistory) ? {
    ...response,
    terminalNotice: response.terminalNotice?.code === "question_pending" ? undefined : response.terminalNotice,
    businessNotice: response.businessNotice?.code === "question_pending" ? undefined : response.businessNotice,
  } : response, [response, ownsQuestionCard, showsQuestionHistory]);
  const visionFailure = useMemo(() => response ? projectVisionFailureNotice(response, key => t(key)) : null, [response, t]);
  const pageVersion = historyTimelinePage?.getVersion();
  const processSupplement = useMemo(() => historyOpen && historyTimelinePage && !historyTimelinePage.complete ? (
    <>{agentProcessSupplement}<TimelineContinuation page={historyTimelinePage} /></>
  ) : agentProcessSupplement, [historyTimelinePage, historyOpen, pageVersion, agentProcessSupplement]);
  const questionRows = useMemo(() => timelineQuestions?.filter(message =>
    message.kind !== "ask" || message.answer.questionId !== pendingQuestionId
      || Boolean(message.question?.visualReview || message.question?.reviewedCaptures?.length || message.question?.unavailableCaptureIds?.length)
  ).map(({ kind, answer, timestamp, question }) => {
    if (kind === "ask") {
      const prompt = answer.question || "";
      const capturePreviews = question ? capturePreviewsForQuestion(question, []) : [];
      const captureContext = chatResourceImageContext && capturePreviews[0] ? {
        ...chatResourceImageContext,
        sessionId: capturePreviews[0].sessionId,
        clientTurnId: capturePreviews[0].clientTurnId || response?.clientTurnId || "",
      } : undefined;
      const businessStatus = item.type === "agent" ? item.response.plan.businessStatus : undefined;
      const actionSummary = question?.kind !== "visual_checkpoint" && businessStatus?.questionId === answer.questionId
        ? businessStatus.userActionSummary : undefined;
      const timeline = item.type === "agent" ? item.timeline || item.response.timeline
        : item.type === "streaming" ? item.timeline : undefined;
      const displayedPrompt = stripVisualReviewNotice(prompt, question?.visualReview?.notice);
      const promptAlreadyInProcess = !actionSummary && timeline?.some(event => event.kind === "assistant" && event.payload?.phase !== "final_answer"
        && Date.parse(event.timestamp || "") <= Date.parse(timestamp) && includesQuestionText(event.payload?.summary || "", displayedPrompt));
      const visualReview = question?.visualReview;
      const hasCaptureEvidence = Boolean(visualReview || capturePreviews.length || question?.unavailableCaptureIds?.length);
      return {
        id: `ask-${answer.questionId}`, timestamp, alreadyInProcess: Boolean(promptAlreadyInProcess && !hasCaptureEvidence),
        row: <div data-chat-question-prompt={answer.questionId} className="px-1 text-chat-body" data-chat-quote-content>
          {actionSummary ? <UserActionSummaryDetails summary={actionSummary} /> : !promptAlreadyInProcess ? <ChatMarkdown text={displayedPrompt} /> : null}
          {hasCaptureEvidence ? <VisualReviewEvidence visualReview={visualReview} captures={capturePreviews} context={captureContext}
            unavailableCaptureIds={question?.unavailableCaptureIds} historyQuestionId={answer.questionId} /> : null}
        </div>,
      };
    }
    return {
      id: answer.id, timestamp,
      row: <div data-chat-nav-anchor={answer.id}>
        <ConversationCard item={answer} attachmentPayloads={attachmentPayloads} questionAlreadyShown onCopyItem={onCopyItem} />
      </div>,
    };
  }), [timelineQuestions, item, pendingQuestionId, attachmentPayloads, onCopyItem, chatResourceImageContext]);
  const rowActions = useRef({ onOpenSubAgent, onOpenChatById, onModifyApproval, onCopyItem });
  rowActions.current = { onOpenSubAgent, onOpenChatById, onModifyApproval, onCopyItem };
  const openChild = useCallback((id: string) => rowActions.current.onOpenSubAgent?.(id), []);
  const openChat = useCallback((id: string) => rowActions.current.onOpenChatById?.(id), []);
  const modifyApproval = useCallback((...args: Parameters<NonNullable<typeof onModifyApproval>>) => rowActions.current.onModifyApproval?.(...args), []);
  const copySteeringItem = useCallback((item: ConversationItem) => rowActions.current.onCopyItem?.(item) ?? Promise.resolve(false), []);
  const steeringOpenChat = onOpenChatById ? openChat : undefined;
  const steeringCopy = onCopyItem ? copySteeringItem : undefined;
  const renderSteeringMessage = useCallback((message: Extract<ConversationItem, { type: "user" }>) => (
    <InterleavedUserMessage
      key={message.id}
      message={message}
      attachmentPayloads={attachmentPayloads}
      navigationAnchor={steeringNavAnchorKeys?.get(message.id)}
      onOpenChatById={steeringOpenChat}
      onCopyItem={steeringCopy}
    />
  ), [attachmentPayloads, steeringNavAnchorKeys, steeringOpenChat, steeringCopy]);
  const unplacedQuestions = new Set(pendingQuestions);
  const renderQuestionActions = !deferPendingQuestionCards && pendingQuestions.length && renderQuestionEntry ? (reply: string) => {
    const entries = [...unplacedQuestions].filter((question) => !inlineActionQuestionIds?.has(question.questionId)
      && includesQuestionText(reply, question.question || ""));
    for (const question of entries) unplacedQuestions.delete(question);
    return entries.length ? entries.map((question) => renderQuestionEntry(question, false)) : null;
  } : undefined;
  const storedAttachments = item.type === "user" || item.type === "question_answer" ? item.attachments : undefined;
  const restoredAttachments = useMemo(
    () => resolveAttachmentPayloadReferences(storedAttachments || [], attachmentPayloads),
    [storedAttachments, attachmentPayloads],
  );
  const streamingCreatedAt = item.type === "streaming" && runtimeActive !== false && !sharedProcess
    ? item.createdAt || item.timeline?.[0]?.timestamp : undefined;
  const [streamingNowMs, setStreamingNowMs] = useState(() => Date.now());
  const [localProcessOpen, setLocalProcessOpen] = useState<boolean>();
  const changeProcessOpen = onProcessOpenChange ?? setLocalProcessOpen;
  useEffect(() => {
    if (!streamingCreatedAt) return undefined;
    setStreamingNowMs(Date.now());
    const timer = window.setInterval(() => setStreamingNowMs(Date.now()), 1_000);
    return () => window.clearInterval(timer);
  }, [streamingCreatedAt]);
  const goalTrigger = item.type === "user" ? goalTriggerFromLegacy(item)
    : item.type === "system_trigger" && item.source === "goal" ? item : undefined;
  if (goalTrigger) {
    return (
      <div role="status" data-chat-system-trigger="goal" data-goal-delivery-id={goalTrigger.goalDeliveryId}
        className="min-w-0 border-l border-border px-3 py-1 text-xs text-muted-foreground">
        {t("chat.backgroundGoalResumed")}
      </div>
    );
  }
  if (item.type === "system_trigger") {
    return (
      <div data-chat-system-trigger="subagent" className="group min-w-0 max-w-[78%] space-y-1">
        <span className="block px-1 text-xs text-muted-foreground" data-user-message-author>
          {userMessageAuthor || t("agent.subagentTask")}
        </span>
        <div className="rounded-xl bg-muted/70 px-3 py-2 text-chat-body text-foreground" data-chat-quote-content>
          <ChatMarkdown text={item.text} />
        </div>
        <MessageActions align="left" createdAt={item.createdAt}
          onCopy={onCopyItem ? () => onCopyItem(item) : undefined} />
      </div>
    );
  }
  if (item.type === "user") {
    const sourceChatId = userMessageAuthor ? undefined : agentRelaySource(item);
    const agentForwarded = sourceChatId !== undefined;
    const attachments = restoredAttachments;
    const displayedText = editing ? editingText : item.text;
    const draftAttachments = editing ? editingAttachments || attachments : attachments;
    const imageAttachments = draftAttachments.filter((attachment) => attachment.dataUrl && attachment.type.startsWith("image/"));
    const otherAttachments = draftAttachments.filter((attachment) => !attachment.dataUrl || !attachment.type.startsWith("image/"));
    const files = otherAttachments.filter((attachment) => !isSelectedTextAttachment(attachment));
    const hasEditingState = Boolean(editing);
    const deliveryLabel = item.queueStatus === "steering" ? t("chat.steering")
      : item.queueStatus === "waiting_for_resources" ? t("chat.waitingForResources")
      : item.queueStatus === "delivery_unverified" ? t("chat.deliveryUnverified")
      : item.queueStatus === "paused" ? t("chat.paused")
      : item.queueStatus === "cancelled" ? t("chat.cancelled") : t("chat.queued");
    const deliveryMetadata = item.queueStatus ? (
      <span
        className="inline-flex items-center gap-1 text-2xs text-muted-foreground"
        data-user-message-status={item.queueStatus}
        role="status"
        data-app-tooltip={deliveryLabel}
        aria-label={deliveryLabel}
      >
        {item.queueStatus === "steering" ? <Loader2 className="h-3.5 w-3.5 animate-spin motion-reduce:animate-none" aria-hidden="true" /> : null}
        {item.queueStatus === "delivery_unverified" ? t("chat.deliveryUnverifiedShort") : deliveryLabel}
      </span>
    ) : undefined;

    if (hasEditingState) {
      return (
        <div className={cn("group flex min-w-0", agentForwarded ? "justify-start" : "justify-end")}>
          <div className={cn("relative flex min-w-0 w-full max-w-[78%] flex-col gap-1.5", agentForwarded ? "items-start" : "items-end")}>
            <AgentRelayAttribution sourceChatId={sourceChatId} lookupChatTitle={lookupChatTitle} onOpenChatById={onOpenChatById} />
            <textarea
              value={displayedText}
              onChange={(event) => onEditTextChange?.(event.target.value)}
              onKeyDown={(event) => {
                if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing || event.keyCode === 229) return;
                event.preventDefault();
                if (!event.repeat && !editSaveDisabledReason) onEditItemSave?.();
              }}
              className="composite-text-input min-h-[90px] w-full resize-none rounded-2xl border border-muted bg-muted px-3 py-2 text-sm"
            />
            {imageAttachments.length ? (
              <div className="flex max-w-full flex-wrap justify-end gap-2">
                {imageAttachments.map((attachment) => (
                  <div key={attachment.id} className="relative">
                    <button
                      type="button"
                      className="block overflow-hidden rounded-lg border border-border bg-muted/70"
                      data-app-tooltip={attachment.name}
                    >
                      <img src={attachment.dataUrl} alt={attachment.name} className="h-20 w-28 object-cover" />
                    </button>
                    <button
                      type="button"
                      className="absolute right-1 top-1 rounded-md border border-border bg-background/90 p-1 text-xs text-foreground"
                      onClick={() => onEditAttachmentRemove?.(attachment.id)}
                      aria-label={t("chat.removeAttachment")}
                      data-app-tooltip={t("chat.removeAttachment")}
                    >
                      <X className="h-3.5 w-3.5" />
                    </button>
                  </div>
                ))}
              </div>
            ) : null}
            {otherAttachments.length ? (
              <div className="max-w-full rounded-xl bg-muted/70 px-3 py-2 text-sm">
                <AttachmentStrip
                  attachments={otherAttachments}
                  compact
                  onRemove={onEditAttachmentRemove}
                />
              </div>
            ) : null}
            <div className="ml-auto flex flex-wrap items-center justify-end gap-2 pt-1">
              {deliveryMetadata}
              {editSaveDisabledReason ? <span role="status" className="text-xs text-muted-foreground">{editSaveDisabledReason}</span> : null}
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={onEditItemCancel}
              >
                {t("chat.cancelEdit")}
              </Button>
              <Button
                type="button"
                size="sm"
                onClick={onEditItemSave}
                disabled={Boolean(editSaveDisabledReason)}
                data-app-tooltip={editSaveDisabledReason || undefined}
              >
                {t("chat.saveEdit")}
              </Button>
            </div>
          </div>
        </div>
      );
    }

    const humanUser = !userMessageAuthor && !agentForwarded;
    const text = userMessageAuthor ? item.text : displayedUserMessageText(item);
    return (
      <div className={cn("group flex min-w-0", humanUser ? "justify-end" : "justify-start")} data-forwarded-by-agent={agentForwarded || undefined}>
        <div className={cn("relative flex min-w-0 max-w-[78%] flex-col gap-1.5", humanUser ? "items-end" : "items-start")}>
          {userMessageAuthor ? <span className="px-1 text-xs text-muted-foreground" data-user-message-author>{userMessageAuthor}</span> : null}
          <AgentRelayAttribution sourceChatId={sourceChatId} lookupChatTitle={lookupChatTitle} onOpenChatById={onOpenChatById} />
          {imageAttachments.length ? <UserImageAttachments messageId={item.id} attachments={imageAttachments} /> : null}
          <UserSelectedTextAttachments attachments={otherAttachments} />
          {text || item.planMode || item.agentMode === "orchestrator" || item.unityCaptureRequested ? (
            <div className={cn("min-w-0 max-w-full rounded-2xl px-4 py-2 text-chat-body text-foreground [&_.chat-markdown]:[overflow-wrap:anywhere]",
              humanUser ? "bg-primary/[0.14] dark:bg-primary/20" : "bg-muted/70")}
              data-user-message-bubble={humanUser || undefined} data-agent-relay-message={agentForwarded || undefined} data-chat-quote-content>
              <UserMessageText text={text} message={item} />
            </div>
          ) : null}
          {files.length ? (
            <div className="max-w-full rounded-xl border border-border/60 bg-background/80 px-2.5 py-1.5 text-sm backdrop-blur-[2px]">
              <AttachmentStrip attachments={files} compact />
            </div>
          ) : null}
          <MessageActions
            align={humanUser ? "right" : "left"}
            createdAt={item.createdAt}
            metadata={deliveryMetadata}
            onCopy={onCopyItem ? () => onCopyItem({ ...item, text }) : undefined}
            onRetry={canRetry ? () => onRetryItem?.(item.id) : undefined}
            onEdit={canEdit ? () => onEditItem?.(item.id) : undefined}
          />
        </div>
      </div>
    );
  }

  if (item.type === "question_answer") {
    const prompt = item.questionKind === "visual_checkpoint" ? "" : item.question?.trim() || item.header?.trim();
    if (item.selectedOptionId === "skip" && !restoredAttachments.length) {
      return (
        <div className="ml-auto w-fit min-w-0 max-w-[78%] rounded-2xl bg-primary/[0.14] px-4 py-2 text-sm text-muted-foreground dark:bg-primary/20"
          data-question-answer={item.questionId} data-question-continuation-input data-question-skipped>
          {prompt ? (
            <details>
              <summary className="cursor-pointer focus-visible:outline-ring">{t("questionCard.skippedConfirmation")}</summary>
              <div className="mt-1.5 [&_.chat-markdown]:[overflow-wrap:anywhere]" data-chat-quote-content>
                <ChatMarkdown text={prompt} className="text-muted-foreground" />
              </div>
            </details>
          ) : (
            <span className="inline-flex items-center gap-1.5">
              <SkipForward className="h-3.5 w-3.5" aria-hidden="true" />
              {t("questionCard.skippedConfirmation")}
            </span>
          )}
        </div>
      );
    }
    const images = restoredAttachments.filter(attachment => attachment.dataUrl && attachment.type.startsWith("image/"));
    const otherAttachments = restoredAttachments.filter(attachment => !attachment.dataUrl || !attachment.type.startsWith("image/"));
    return (
      <div className="group flex min-w-0 justify-end" data-question-answer={item.questionId} data-question-continuation-input>
        <div className="flex min-w-0 max-w-[78%] flex-col items-end gap-1.5">
          {prompt || item.text ? (
            <div className="min-w-0 max-w-full space-y-1 rounded-2xl bg-primary/[0.14] px-4 py-2 text-chat-body text-foreground dark:bg-primary/20 [&_.chat-markdown]:[overflow-wrap:anywhere]" data-user-message-bubble>
              {prompt ? (
                <div className="text-muted-foreground" data-question-answer-anchor={item.questionId}
                  data-chat-question-prompt={questionAlreadyShown ? undefined : item.questionId} data-question-answer-question data-chat-quote-content>
                  <details className="group/prompt">
                    <summary className="cursor-pointer list-none focus-visible:outline-ring [&::-webkit-details-marker]:hidden">
                      <ChatMarkdown text={prompt} className="line-clamp-1 text-muted-foreground group-open/prompt:line-clamp-none" />
                    </summary>
                  </details>
                </div>
              ) : null}
              {item.text ? (
                <div data-question-answer-text data-question-answer-value data-chat-quote-content>
                  <ChatMarkdown text={item.text} />
                </div>
              ) : null}
            </div>
          ) : null}
          {images.length ? <UserImageAttachments messageId={item.id} attachments={images} /> : null}
          {otherAttachments.length ? <AttachmentStrip attachments={otherAttachments} compact /> : null}
          {item.text && onCopyItem ? <MessageActions align="right" createdAt={item.updatedAt}
            onCopy={() => onCopyItem({ type: "user", id: item.id, text: item.text })} /> : null}
        </div>
      </div>
    );
  }

  if (item.type === "error") {
    const codeKey = chatRunErrorKey(item.code, item.text);
    const runtimeUnreachable = codeKey === "errors.runtime.runtime_unreachable";
    const codeText = t(codeKey, { defaultValue: t("chat.runError") });
    return (
      <div className="px-1 py-1 text-xs text-muted-foreground" data-chat-turn-error>
        <div className="flex items-start gap-1.5" role={canRetry ? "alert" : undefined}>
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          <span className="break-words">{codeText}</span>
        </div>
        {runtimeUnreachable && canRetry && onOpenDoctor ? (
          <Button type="button" variant="ghost" size="xs" onClick={onOpenDoctor}>
            {t("sidebar.doctor")}
          </Button>
        ) : null}
        <MessageActions
          onRetry={canRetry ? () => onRetryItem?.(item.id) : undefined}
        />
      </div>
    );
  }

  if (item.type === "result") {
    const renderOutput = (result: typeof item.result) => result && <>
      <DataLine label={t("shell.elapsed")} value={`${result.durationSeconds}s`} />
      <OutputBlock label={t("shell.output")} value={result.stdout} />
      {result.stderr && <OutputBlock label={t("shell.errorOutput")} value={result.stderr} danger />}
    </>;
    return (
      <div className="group flex justify-start">
        <div className="relative w-full max-w-[85%] space-y-1">
          <RunRow
            icon="command"
            showStatus={false}
            title={item.result?.command || (item.error === "rejected" ? t("agent.rejected") : t("agent.executionResult"))}
            statusTone={item.result ? (item.result.ok ? "ok" : "danger") : "muted"}
            statusLabel={item.result ? t("shell.exitCode", { code: item.result.exitCode }) : item.error || "result"}
          >
            {item.error ? <DataLine label={t("skills.error")} value={item.error} /> : null}
            {item.detailRef ? <ChatToolDetail key={JSON.stringify(item.detailRef)} locator={item.detailRef} status={item.error || ""}>
              {step => renderOutput(step.result as typeof item.result)}
            </ChatToolDetail> : renderOutput(item.result)}
          </RunRow>
          <MessageActions
            createdAt={item.createdAt}
            onRetry={canRetry ? () => onRetryItem?.(item.id) : undefined}
          />
        </div>
      </div>
    );
  }

  if (item.type === "approval_revision") {
    return (
      <div className="group flex justify-start" data-approval-revision={item.approvalId}>
        <div className="relative w-full max-w-[85%] rounded-xl border border-warning/30 bg-warning/5 px-3 py-2 text-xs text-muted-foreground">
          <div className="font-medium text-foreground">{t("approval.revisionRequestedTitle")}</div>
          <p className="mt-1">{t("approval.revisionRequestedDescription", { target: item.targetTool || t("approval.thisApproval") })}</p>
          <p className="mt-1">{t("approval.revisionRetrying")}</p>
          {item.reason ? <p className="mt-1" data-approval-revision-reason>{t("approval.revisionReasonLabel")}: {item.reason}</p> : null}
          <MessageActions createdAt={item.createdAt} />
        </div>
      </div>
    );
  }

  if (item.type === "compact") {
    if (item.timelineEventId) return null;
    const running = item.status === "running";
    const usageChange = typeof item.beforeTokens === "number" && typeof item.afterTokens === "number"
      ? t("compact.usageChange", { before: formatCount(item.beforeTokens), after: formatCount(item.afterTokens) })
      : "";
    return (
      <div className="group flex max-w-[85%] items-center gap-3 py-1 text-xs text-muted-foreground">
        <div className="h-px flex-1 bg-border/70" />
        <div className="flex shrink-0 items-center gap-1.5">
          {running ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Check className="h-3.5 w-3.5" />}
          <span>{item.text}{usageChange ? ` · ${usageChange}` : ""}</span>
        </div>
        <div className="h-px flex-1 bg-border/70" />
      </div>
    );
  }

  if (item.type === "subagent") {
    // Keep older transcript records intact; subagent details live in the sidebar.
    return null;
  }

  if (item.type === "timeline_event") {
    if (item.event.kind === "subagent") return null;
    const timelineRows = buildDurableTimelineRows([item.event], undefined, [], { live: true });
    if (!timelineRows.length) return null;
    return (
      <div className="group flex justify-start" data-vrcforge-timeline-event={item.event.kind}>
        <div className="relative w-full max-w-[85%] space-y-1.5">
          <ToolDiagnosticsContext.Provider value={developerOptionsEnabled}>{timelineRows}</ToolDiagnosticsContext.Provider>
        </div>
      </div>
    );
  }

  const isStreaming = item.type === "streaming";
  if (isStreaming && item.id.startsWith("question-continuation:") && runtimeActive !== true && !item.text && !item.timeline?.length && !pendingQuestions.length) {
    return null;
  }

  const sessionId = isStreaming ? "" : (response!.sessionId || response!.session_id);
  const clientTurnId = isStreaming ? item.clientTurnId : (response!.clientTurnId || "");
  const turnIdentity = clientTurnId || (isStreaming ? item.turnId : (response!.turnId || response!.turn_id)) || item.id;

  let resourceImageContext: ChatResourceImageScope | null = null;
  if (isStreaming) {
    const captureEvents = (item.timeline || []).filter(event => event.kind === "tool_result" && event.payload.captures?.length);
    const firstUri = captureEvents[0]?.payload.captures?.[0]?.preview.resourceUri;
    let captureSessionId = "";
    try { captureSessionId = new URL(firstUri || "").searchParams.get("context")?.replace(/^runtime:/, "") || ""; } catch { /* No valid capture yet. */ }
    if (chatResourceImageContext && captureSessionId) {
      resourceImageContext = { ...chatResourceImageContext, sessionId: captureSessionId, clientTurnId: item.clientTurnId };
    }
  } else if (chatResourceImageContext && sessionId && clientTurnId) {
    resourceImageContext = { ...chatResourceImageContext, sessionId, clientTurnId };
  }

  let lastAssistantText: string | undefined;
  if (isStreaming) {
    for (let i = (item.timeline?.length || 0) - 1; i >= 0; i--) {
      const event = item.timeline![i];
      if (event.kind === "assistant" && event.payload.summary) { lastAssistantText = event.payload.summary; break; }
    }
  }
  const showLiveText = Boolean(isStreaming && item.text && item.text.trim() !== lastAssistantText?.trim());
  const liveReply = showLiveText && isStreaming ? <div className="text-chat-body" data-chat-live-reply data-chat-quote-content><ChatMarkdown text={item.text} /></div> : null;
  const liveQuestionActions = showLiveText && isStreaming ? renderQuestionActions?.(item.text) : null;

  const hasFinalAnswer = response
    ? materializeRuntimeTimeline(response).some(isFinalAssistantTimelineEvent)
    : false;
  const finalVisualReview = !isStreaming && response && !pendingQuestionId && hasFinalAnswer
    ? response.plan.visualReview : undefined;
  const finalReviewCaptures = finalVisualReview ? capturePreviewsForQuestion({
    originClientTurnId: response?.clientTurnId,
    sessionId: response?.sessionId || response?.session_id,
    visualReview: finalVisualReview,
  }, []) : [];
  const finalReviewContext = chatResourceImageContext && finalReviewCaptures[0] ? {
    ...chatResourceImageContext,
    sessionId: finalReviewCaptures[0].sessionId,
    clientTurnId: finalReviewCaptures[0].clientTurnId || response?.clientTurnId || "",
  } : resourceImageContext;
  const approvalWaitWithoutReply = response
    ? response.plan.completionGate?.reason === "approval_pending" && !hasFinalAnswer
    : false;
  const subAgentWaitWithoutReply = response
    ? isWaitingForSubAgent(response.plan) && !hasFinalAnswer && !publicFinalDialogue(response)
    : false;
  const showReplyActions = !sharedProcess || (sharedProcess.last && !sharedProcess.live && !sharedProcess.waitingForUser && !sharedProcess.waitingForApproval);
  const showTurnFooter = showReplyActions && !approvalWaitWithoutReply && !subAgentWaitWithoutReply;
  const model = response && showTurnFooter && !isInterruptedRuntimeTurn(response)
    ? chatModelName(response.model) : "";
  const awaitingApproval = Boolean(response && !hidePendingApproval && response.shell?.status === "pending_approval");
  const completedAtMs = response
    ? Date.parse((item.type === "agent" ? item.completedAt : undefined) || response.completedAt || "")
    : Number.NaN;
  const turnStates = response
    ? [response.status, response.turnStatus?.status, response.plan.nextStep].map(status => status?.trim().toLowerCase() || "")
    : [];
  const forkableReply = response && onForkItem && showTurnFooter && runtimeActive !== true
    && !turnStates.some(status => UNFINISHED_TURN_STATES.has(status) || isActiveRuntimeRunStatus(status))
    && (Number.isFinite(completedAtMs) || hasEndedTurn(response))
    && publicFinalDialogue(response);

  const streamingRows = isStreaming ? buildDurableTimelineRows(item.timeline, undefined, [], {
    presentation,
    processSupplement,
    live: runtimeActive ?? true,
    waiting: waitingForUser || item.phase === "waiting_for_approval",
    renderElapsed: true,
    processTitleElapsed: elapsedSecondsSince(streamingCreatedAt, streamingNowMs),
    sharedProcess,
    childThreads,
    activeSubAgentEvents,
    questionRows,
    interleavedUserMessages,
    processOpen: processOpen ?? localProcessOpen,
    onProcessOpenChange: changeProcessOpen,
    renderInterleavedUserMessage: renderSteeringMessage,
    onOpenChatById: onOpenChatById ? openChat : undefined,
    onOpenSubAgent: onOpenSubAgent ? openChild : undefined,
    renderQuestionActions,
  })
    : undefined;
  const rowOptions: AgentRowOptions | undefined = isStreaming ? undefined : {
    durableTimeline, presentation,
    response: rowResponse!,
    shell: response!.shell,
    vision: response!.vision,
    skill: response!.skill,
    write: response!.write,
    approval,
    approvalAction,
    onModifyApproval: onModifyApproval ? modifyApproval : undefined,
    awaitingApproval,
    waitingForUser: waitingForUser || ownsQuestionCard,
    elapsedSeconds: (() => {
      const computed = Number.isFinite(completedAtMs)
        ? elapsedSecondsSince(response!.startedAt || response!.timeline?.[0]?.timestamp || item.createdAt, completedAtMs) : undefined;
      if (item.elapsedSeconds === undefined && computed === undefined) return undefined;
      return Math.max(item.elapsedSeconds ?? 0, computed ?? 0);
    })(),
    hideTurnMetadata: compactAgentReply,
    sharedProcess,
    childThreads,
    activeSubAgentEvents: activeSubAgentEvents?.size ? activeSubAgentEvents : undefined,
    automaticWait,
    questionRows,
    interleavedUserMessages,
    processOpen: processOpen ?? localProcessOpen,
    historyOpen,
    onProcessOpenChange: changeProcessOpen,
    renderInterleavedUserMessage: interleavedUserMessages.length ? renderSteeringMessage : undefined,
    onOpenChatById: onOpenChatById ? openChat : undefined,
    onOpenSubAgent: onOpenSubAgent ? openChild : undefined,
    replySupplement: agentReplySupplement,
    pauseSupplement: agentPauseSupplement,
    processSupplement,
    renderQuestionActions,
    live: runtimeActive ?? false,
    t,
  };
  // Inline questions mark their placement as rows are built. Other settled
  // rows can reuse the component when only the workspace callbacks change.
  const timelineRows = rowOptions ? (renderQuestionActions ? buildAgentTimelineRows(rowOptions) : <SettledTimelineRows {...rowOptions} />) : streamingRows;


  return (
    <ChatResourceImageContext.Provider value={resourceImageContext}>
      <div
        className="group flex justify-start"
        data-vrcforge-turn-card={turnIdentity}
        data-vrcforge-turn-state={isStreaming ? "streaming" : "settled"}
        data-conversation-streaming-turn={isStreaming ? item.clientTurnId : undefined}
        data-vrcforge-agent-client-turn={!isStreaming ? (response?.clientTurnId || undefined) : undefined}
      >
        <div className="relative flex w-full flex-col gap-3 text-sm leading-relaxed">
          {initialUserContent}
          {sharedProcess?.first && !sharedProcess.managedByContainer ? <SharedTurnProcessHeader process={sharedProcess} /> : null}
          {finalVisualReview ? <VisualReviewEvidence visualReview={finalVisualReview} captures={finalReviewCaptures} context={finalReviewContext}
            onRequestFollowup={onRequestVisualReview} /> : null}
          <div
            className="space-y-3 empty:hidden"
            data-vrcforge-turn-timeline
            data-vrcforge-live-runtime-timeline={isStreaming ? "" : undefined}
          >
            <TimelineApprovalRuns.Provider value={approvalRuns}>
              <SteeringTitleLookup.Provider value={lookupChatTitle}>
                <ToolDiagnosticsContext.Provider value={developerOptionsEnabled}>{timelineRows}</ToolDiagnosticsContext.Provider>
              </SteeringTitleLookup.Provider>
            </TimelineApprovalRuns.Provider>
          </div>
          {sourceItem.type === "streaming" && <LiveReasoningBlock item={sourceItem} />}
          {isStreaming ? (
            inlineQuestions ? (liveQuestionActions ? <div>{liveReply}{liveQuestionActions}</div> : liveReply)
              : sourceItem.type === "streaming" ? <LiveReply item={sourceItem} lastAssistantText={lastAssistantText} /> : null
          ) : null}
          {isStreaming && streamingStatus && sourceItem.type === "streaming" ? (
            <StreamingPhaseStatus
              item={sourceItem}
              hasProcessHeader={Boolean(sharedProcess)}
              preparing={streamingStatus.preparing}
              nowMs={streamingStatus.nowMs}
              runtimeActive={runtimeActive}
              suppressed={streamingStatus.suppressed}
              waitingForUser={streamingStatus.waitingForUser}
            />
          ) : null}
          {!deferPendingQuestionCards ? [...unplacedQuestions].map((question) => renderQuestionEntry?.(question, true)) : null}
          {waitingForUser && !isStreaming && !deferPendingQuestionCards ? (
            <div className="px-1 text-chat-detail text-muted-foreground" data-chat-awaiting-user role="status">{t("chat.runtimePhase.waitingForUser")}</div>
          ) : null}
          {visionFailure ? (
            <p className="flex items-start gap-1.5 text-xs text-muted-foreground" data-chat-vision-error>
              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              <span className="break-words">{visionFailure.message}</span>
            </p>
          ) : null}
          {!isStreaming && response && !compactAgentReply ? <MessageActions
            preferTooltipBelow
            onInspectRequests={showTurnFooter ? onInspectRequests : undefined}
            createdAt={showTurnFooter ? assistantReplyTimestamp(item) : undefined}
            metadata={model ? <span data-agent-turn-provider className="min-w-0 max-w-[45%] truncate text-2xs">{model}</span> : null}
            memoryUsage={response.memoryUsage}
            onCopy={showTurnFooter && (copyableReply || response.timelineTruncated) && onCopyItem ? () =>
              onCopyItem({ ...item, response }) : undefined}
            onFork={forkableReply && onForkItem ? () => onForkItem(item.id) : undefined}
            onRetry={showReplyActions && (!subAgentWaitWithoutReply || !automaticWait) && canRetry && !isInterruptedRuntimeTurn(response) ? () => onRetryItem?.(item.id) : undefined}
            onEdit={showTurnFooter && canEdit ? () => onEditItem?.(item.id) : undefined}
            onSaveAsSkill={saveOperationSummary ? () => onSaveOperationAsSkill?.(saveOperationSummary) : undefined}
            saveOperationTool={saveOperationTool}
            saveOperationClientTurnId={response.clientTurnId}
          /> : null}
        </div>
      </div>
    </ChatResourceImageContext.Provider>
  );
}

type RelayAttributionProps = {
  sourceChatId?: string;
  lookupChatTitle?: (chatId: string) => string | undefined;
  onOpenChatById?: (chatId: string) => void;
};

function AgentRelayAttribution({ sourceChatId, lookupChatTitle, onOpenChatById }: RelayAttributionProps) {
  const { t } = useTranslation();
  if (sourceChatId === undefined) return null;
  const title = sourceChatId && (lookupChatTitle?.(sourceChatId)?.trim() || sourceChatId);
  return (
    <div className="flex w-full flex-wrap items-center gap-1.5 text-2xs text-muted-foreground" data-forwarded-agent-attribution>
      <span>{t("chat.forwardedByAgent")}</span>
      {sourceChatId ? (
        <ChatDeepLink chatId={sourceChatId} href={chatDeepLink(sourceChatId)}
          className="inline-flex min-w-0 items-center gap-1 underline-offset-2 hover:text-foreground hover:underline"
          data-app-tooltip={t("chat.openSourceConversation")}
          data-open-conversation={sourceChatId}
          onOpenFallback={onOpenChatById ? () => onOpenChatById(sourceChatId) : undefined}
        >
          <ExternalLink className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          <span className="truncate">{title}</span>
        </ChatDeepLink>
      ) : title ? <span className="truncate">{title}</span> : null}
    </div>
  );
}

function InterleavedUserMessage({ message, attachmentPayloads, navigationAnchor, onOpenChatById, onCopyItem }: {
  message: Extract<ConversationItem, { type: "user" }>;
  attachmentPayloads?: AttachmentPayloadVault;
  navigationAnchor?: string;
  onCopyItem?: (item: ConversationItem) => Promise<boolean>;
} & Pick<RelayAttributionProps, "onOpenChatById">) {
  const lookupChatTitle = useContext(SteeringTitleLookup);
  const sourceChatId = agentRelaySource(message);
  const agentForwarded = sourceChatId !== undefined;
  const text = displayedUserMessageText(message);
  const attachments = resolveAttachmentPayloadReferences(message.attachments || [], attachmentPayloads);
  const images = attachments.filter((attachment) => attachment.dataUrl && attachment.type.startsWith("image/"));
  const otherAttachments = attachments.filter((attachment) => !attachment.dataUrl || !attachment.type.startsWith("image/"));
  const files = otherAttachments.filter((attachment) => !isSelectedTextAttachment(attachment));
  return (
    <div className={cn("group flex min-w-0", agentForwarded ? "justify-start" : "justify-end")}
      data-chat-steering-message={message.id} data-conversation-item-id={message.id}
      data-chat-nav-anchor={navigationAnchor} data-forwarded-by-agent={agentForwarded || undefined}>
      <div className={cn("relative flex min-w-0 max-w-[78%] flex-col gap-1.5", agentForwarded ? "items-start" : "items-end")}>
        <AgentRelayAttribution sourceChatId={sourceChatId} lookupChatTitle={lookupChatTitle} onOpenChatById={onOpenChatById} />
        {images.length ? <UserImageAttachments messageId={message.id} attachments={images} /> : null}
        <UserSelectedTextAttachments attachments={otherAttachments} />
        {text || message.planMode || message.agentMode === "orchestrator" || message.unityCaptureRequested ? (
          <div className={cn("min-w-0 max-w-full rounded-2xl px-4 py-2 text-chat-body text-foreground [&_.chat-markdown]:[overflow-wrap:anywhere]",
            agentForwarded ? "bg-muted/70" : "bg-primary/[0.14] dark:bg-primary/20")}
            data-user-message-bubble={!agentForwarded || undefined} data-agent-relay-message={agentForwarded || undefined} data-chat-quote-content>
            <UserMessageText text={text} message={message} />
          </div>
        ) : null}
        {files.length ? (
          <div className="max-w-full rounded-xl bg-muted/70 px-3 py-2 text-sm">
            <AttachmentStrip attachments={files} compact />
          </div>
        ) : null}
        <MessageActions align={agentForwarded ? "left" : "right"} createdAt={message.createdAt}
          onCopy={agentForwarded && onCopyItem ? () => onCopyItem({ ...message, text }) : undefined} />
      </div>
    </div>
  );
}

function UserSelectedTextAttachments({ attachments }: { attachments: ChatAttachment[] }) {
  const selected = attachments.filter(isSelectedTextAttachment);
  return selected.length ? (
    <div className="max-w-full [&>div]:mt-0" data-user-message-selected-text>
      <AttachmentStrip attachments={selected} compact />
    </div>
  ) : null;
}

export function UserImageAttachments({
  messageId,
  attachments,
}: {
  messageId?: string;
  attachments: ChatAttachment[];
}) {
  const [preview, setPreview] = useState<ChatAttachment | null>(null);
  const { t } = useTranslation();
  useEffect(() => {
    const openRequestedAttachment = (event: Event) => {
      const detail = (event as CustomEvent<{ messageId?: string; attachmentId?: string }>).detail;
      if (!detail || detail.messageId !== messageId) {
        return;
      }
      const attachment = attachments.find((item) => item.id === detail.attachmentId && Boolean(item.dataUrl));
      if (attachment) {
        setPreview(attachment);
      }
    };
    window.addEventListener("vrcforge-open-chat-attachment", openRequestedAttachment);
    return () => window.removeEventListener("vrcforge-open-chat-attachment", openRequestedAttachment);
  }, [attachments, messageId]);
  if (!attachments.length) {
    return null;
  }
  return (
    <>
      <div className="flex flex-wrap justify-end gap-2">
        {attachments.map((attachment) => (
          <div key={attachment.id} className="relative">
            <button
              type="button"
              className="block cursor-zoom-in overflow-hidden rounded-lg border border-border bg-muted/70 transition hover:border-foreground/30 focus:outline-none focus:ring-2 focus:ring-ring"
              onClick={() => setPreview(attachment)}
              aria-haspopup="dialog"
              aria-label={t("chat.imagePreview")}
              data-app-tooltip={attachment.name}
            >
              <img src={attachment.dataUrl} alt={attachment.name} className="h-20 w-28 object-contain" />
            </button>
          </div>
        ))}
      </div>
      {preview?.dataUrl ? (
        <ChatImagePreview src={preview.dataUrl} alt={preview.name} onClose={() => setPreview(null)} />
      ) : null}
    </>
  );
}

function LiveReply({ item, lastAssistantText }: { item: Extract<ConversationItem, { type: "streaming" }>; lastAssistantText?: string }) {
  const text = useRuntimeTurnValue(item, stream => stream.text);
  return text && text.trim() !== lastAssistantText?.trim()
    ? <div className="text-chat-body" data-chat-live-reply data-chat-quote-content><ChatMarkdown text={text} /></div> : null;
}

export function StreamingPhaseStatus({ item: source, nowMs, runtimeActive, preparing, suppressed, waitingForUser, hasProcessHeader }: { hasProcessHeader?: boolean; item: Extract<ConversationItem, { type: "streaming" }>; nowMs?: number; runtimeActive?: boolean; preparing?: boolean; suppressed?: boolean; waitingForUser?: boolean }) {
  const stream = useRuntimeTurnValue(source, current => current);
  const item = preparing && !stream.phase ? { ...stream, phase: "preparing" as const } : stream;
  const activeOperation = useMemo(() => (item.phase === "running_tool" || item.phase === "waiting_for_model")
    ? currentStreamingOperation(item.timeline || [], item.activeCallId) : undefined,
    [item.timeline, item.phase, item.activeCallId]);
  const running = item.phase === "running_tool" || Boolean(activeOperation);
  const modelWaiting = !running && item.phase === "waiting_for_model";
  const awaitingUser = waitingForUser || item.phase === "waiting_for_approval";
  const timedPhase = !awaitingUser && (running || modelWaiting || item.phase === "compacting_context");
  const workingActive = !hasProcessHeader && !awaitingUser && !timedPhase && !item.stopRequested;
  const [activityNow, setActivityNow] = useState(() => Date.now());
  useEffect(() => {
    if (nowMs !== undefined || runtimeActive === false || suppressed || (!timedPhase && !workingActive) || item.stopRequested) return;
    setActivityNow(Date.now());
    const timer = window.setInterval(() => setActivityNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [nowMs, runtimeActive, suppressed, timedPhase, workingActive, item.phaseStartedAt, item.createdAt, item.stopRequested]);
  const { t } = useTranslation();
  if (item.stopRequested) {
    return <div className="mt-3 px-1 text-chat-detail text-muted-foreground" data-chat-current-activity data-vrcforge-streaming-phase="stopping" role="status">{t("chat.stopping")}</div>;
  }
  if (suppressed || (runtimeActive === false && !awaitingUser)) return null;
  if (awaitingUser) {
    const label = t("chat.runtimePhase.waitingForUser");
    return <div className="chat-current-activity mt-3 px-1 text-chat-detail text-muted-foreground" data-chat-current-activity data-vrcforge-streaming-phase={item.phase === "waiting_for_approval" ? item.phase : "waiting_for_user"} role="status">
      <span className="chat-current-activity__label">{label}</span>
    </div>;
  }
  const reconnectAttempt = modelWaiting ? item.providerRetry?.attempt : undefined;
  const emptyResponse = reconnectAttempt !== undefined && item.providerRetry?.reason === "empty_response";
  const reconnecting = reconnectAttempt !== undefined && !emptyResponse;
  const waitingWindow = reconnectAttempt === undefined && modelWaiting
    ? providerWaitingWindow(item.providerLastActivityAt, nowMs ?? activityNow)
    : undefined;
  const parts = visibleParts(item);
  const summary = parts?.find(part => part.regime === "summary")?.summary.trim();
  // A waiting phase can precede dispatch. Only a provider request owns a thinking indicator.
  const thinking = item.providerRequestIndex !== undefined && !parts?.some(part => part.regime === "raw" && !part.done);
  if (modelWaiting && reconnectAttempt === undefined && waitingWindow === undefined
    && (summary || thinking)) {
    return (
      <div className="chat-current-activity mt-3 min-w-0 px-1 text-chat-detail text-muted-foreground" data-chat-current-activity data-vrcforge-streaming-phase={item.phase}>
        <div className="chat-current-activity__label" data-active role="status">
          {summary ? <ChatMarkdown text={summary} allowImages={false}
            className="text-inherit [&_*]:text-inherit [&_:is(h1,h2,h3,h4,h5,h6,p)]:my-0 [&_:is(h1,h2,h3,h4,h5,h6)]:text-[1em]" />
            : t("chat.runtimePhase.thinking")}
        </div>
      </div>
    );
  }
  const effectiveNow = nowMs ?? activityNow;
  const phaseStart = activeOperation && item.phase !== "running_tool"
    ? activeOperation.startedAt : item.phaseStartedAt || activeOperation?.startedAt;
  const phaseElapsed = timedPhase ? elapsedSecondsSince(phaseStart, effectiveNow) : undefined;
  const workingElapsed = workingActive
    ? elapsedSecondsSince(item.createdAt || item.timeline?.[0]?.timestamp, effectiveNow) : undefined;
  const displayedElapsed = phaseElapsed ?? workingElapsed;
  const formatElapsed = (seconds: number) => seconds >= 3600
    ? t("format.hoursMinutes", { h: Math.floor(seconds / 3600), m: Math.floor((seconds % 3600) / 60) })
    : seconds >= 60
      ? t("format.minutesSeconds", { m: Math.floor(seconds / 60), s: seconds % 60 })
      : t("format.seconds", { n: seconds });
  const elapsedLabel = displayedElapsed === undefined ? null : (
    <span className="tabular-nums"
      {...(phaseElapsed !== undefined ? { "data-chat-phase-elapsed": true } : { "data-chat-working-elapsed": true })}>
      {formatElapsed(displayedElapsed)}
    </span>
  );
  const phaseLabel = emptyResponse
    ? t(item.providerRetry?.terminal ? "chat.runtimePhase.emptyResponse" : "chat.runtimePhase.retryEmptyResponse")
    : reconnecting
      ? t("chat.runtimePhase.reconnecting", { attempt: reconnectAttempt, max: item.providerRetry?.max || 5 })
      : waitingWindow
        ? t("chat.runtimePhase.waitingForModelProgress")
        : streamingPhaseLabel(item.phase, t);
  const activeIcon = activeOperation && activityIcon(activeOperation);
  const ActiveIcon = activeIcon && activityIcons[activeIcon];
  const tool = item.runningTool || activeOperation?.label;
  const operationNameKey = tool && toolOperationDisplayKey(tool);
  const operation = operationNameKey ? t(operationNameKey)
    : tool ? t("chat.runtimePhase.callingTool", { tool: tool.replace(/^(?:vrcforge_|unity_)+/, "").replace(/_/g, " ") }) : phaseLabel;
  const label = (tool && concreteTitle(tool, activeOperation?.targetLabel, activeOperation?.targetCount, true, activeOperation?.status, activeOperation?.projectLabel))
    || [operation, activeOperation?.targetLabel].filter(Boolean).join(" · ");
  const waiting = waitingWindow !== undefined;
  const reconnectDetail = item.providerRetry?.terminal === "NO_MORE_RETRY"
    ? t("chat.runtimePhase.reconnectingRetry")
    : waitingWindow !== undefined
      ? waitingWindow === 5
        ? t("chat.runtimePhase.waitingForModelTimeout")
        : t("chat.runtimePhase.waitingForModelDetail")
      : t("chat.runtimePhase.reconnectingDetail");
  const active = !waiting && reconnectAttempt === undefined && item.phase !== "waiting_for_approval";
  const content = <span className="chat-current-activity__label min-w-0 truncate" data-active={active || undefined} role="status">{label}</span>;
  return (
    <div className="chat-current-activity mt-3 px-1 text-chat-detail text-muted-foreground" data-chat-current-activity data-vrcforge-streaming-phase={running ? "running_tool" : item.phase || "unknown"}>
      {reconnecting || waiting ? (
        <details className="group">
          <summary className="group flex cursor-pointer list-none items-center gap-2 text-left [&::-webkit-details-marker]:hidden">
            {content}
            {elapsedLabel}
            <ChevronRight className="h-3.5 w-3.5 transition-transform group-open:rotate-90" aria-hidden="true" />
          </summary>
          <p className="mt-1 pl-5 text-xs text-muted-foreground">{reconnectDetail}</p>
        </details>
      ) : (
        <div className="flex items-center gap-2">
          {ActiveIcon ? <ActiveIcon data-activity-icon={activeIcon} className="size-3.5 shrink-0" aria-hidden="true" /> : null}
          {content}{elapsedLabel}
          {running && (phaseElapsed ?? 0) > 30 ? <span className="shrink-0">{t("chat.runtimePhase.toolStillRunning")}</span> : null}
        </div>
      )}
    </div>
  );
}

function currentStreamingOperation(timeline: NonNullable<Extract<ConversationItem, { type: "streaming" }>['timeline']>, callId?: string) {
  const entries = buildTimelinePresentation(timeline).entries;
  for (const entry of entries.reverse()) {
    if (entry.type !== "batch") continue;
    const active = [...entry.invocations].reverse().find(call => !callId || call.id === callId);
    if (!active) continue;
    if (!["prepared", "started", "dispatched", "running", "pending"].includes(active.status)) return undefined;
    if (!callId && timeline.some(event => event.kind === "phase" && event.payload.phase === "waiting_for_model"
      && Date.parse(event.timestamp) > Date.parse(active.startedAt))) return undefined;
    return active;
  }
  return undefined;
}

function UserMessageText({ text, message }: { text: string; message: Extract<ConversationItem, { type: "user" }> }) {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const [firstParagraph] = text.split("\n\n", 1);
  const hasUnityCue = firstParagraph.length < text.length && SUPPORTED_LOCALES.some(({ code }) =>
    i18n.getResource(code, "translation", "computerUse.unityCue") === firstParagraph,
  );
  // The Unity cue belongs to the agent prompt. The message shows the same label as the composer.
  const body = hasUnityCue ? text.slice(firstParagraph.length + 2) : text;
  const label = message.computerUse || hasUnityCue || message.unityCaptureRequested || message.planMode || message.agentMode === "orchestrator" ? (
    <div className="mb-1 flex flex-wrap gap-x-2">
      {message.computerUse || hasUnityCue ? <ComposerToolLabel tool="desktop" /> : null}
      {message.unityCaptureRequested ? <ComposerToolLabel tool="screenshot" /> : null}
      {message.planMode ? <ComposerToolLabel tool="plan" /> : null}
      {message.agentMode === "orchestrator" && !message.planMode ? <ComposerToolLabel tool="orchestrator" /> : null}
    </div>
  ) : null;
  const messageBody = body ? <ChatMarkdown text={body} expandedBody /> : null;
  const longMessage = body.length > 600 || body.split("\n").length > 8;
  if (!longMessage) return <>{label}{messageBody}</>;
  return (
    <>
      {label}
      <details className="group/message min-w-0" data-user-message-disclosure onToggle={event => setExpanded(event.currentTarget.open)}>
        <summary className="cursor-pointer list-none rounded-sm focus-visible:outline focus-visible:outline-2 focus-visible:outline-ring [&::-webkit-details-marker]:hidden">
          <span className="mb-2 line-clamp-6 whitespace-pre-wrap leading-relaxed [overflow-wrap:anywhere] group-open/message:hidden">
            {body.slice(0, 600)}{body.length > 600 ? "…" : ""}
          </span>
          <span className="flex items-center gap-1 text-xs text-muted-foreground">
            <ChevronRight className="h-3.5 w-3.5 shrink-0 transition-transform group-open/message:rotate-90" aria-hidden="true" />
            <span className="group-open/message:hidden">{t("common.expand")}</span>
            <span className="hidden group-open/message:inline">{t("common.collapse")}</span>
          </span>
        </summary>
        {expanded ? <div className="mt-2 min-w-0">{messageBody}</div> : null}
      </details>
    </>
  );
}

function streamingPhaseLabel(phase: AgentRuntimePhase | undefined, t: typeof i18n.t): string {
  switch (phase) {
    case "preparing":
      return t("chat.runtimePhase.preparing");
    case "compacting_context":
      return t("chat.runtimePhase.compactingContext");
    case "waiting_for_model":
      return t("chat.runtimePhase.waitingForModel");
    case "receiving_response":
      return t("chat.runtimePhase.receivingResponse");
    case "running_tool":
      return t("chat.runtimePhase.runningTool");
    case "waiting_for_approval":
      return t("chat.runtimePhase.waitingForUser");
    case "verifying":
      return t("chat.runtimePhase.verifying");
    default:
      return t("thinking.workingOnIt");
  }
}

function MessageActions({
  align = "left",
  onInspectRequests,
  preferTooltipBelow,
  createdAt,
  metadata,
  memoryUsage,
  onCopy,
  onFork,
  onRetry,
  onEdit,
  onSaveAsSkill,
  saveOperationTool,
  saveOperationClientTurnId,
}: {
  align?: "left" | "right";
  onInspectRequests?: () => void;
  preferTooltipBelow?: boolean;
  createdAt?: string | number;
  metadata?: ReactNode;
  memoryUsage?: AgentRuntimeResponse["memoryUsage"];
  onCopy?: () => Promise<boolean>;
  onFork?: () => void;
  onRetry?: () => void;
  onEdit?: () => void;
  onSaveAsSkill?: () => void;
  saveOperationTool?: string;
  saveOperationClientTurnId?: string;
}) {
  const { t } = useTranslation();
  const [memoryExpanded, setMemoryExpanded] = useState(false);
  const memoryPanelId = useId();
  const memoryLabel = memoryUsage?.length ? t("chat.memoryUsage", { count: memoryUsage.length }) : "";
  const timestamp = typeof createdAt === "number" ? createdAt : parseMessageTimestamp(createdAt);
  const timeLabel = formatLocalMessageTime(timestamp, i18n.language);
  const time = timestamp !== undefined && timeLabel ? (
    <time dateTime={new Date(timestamp).toISOString()} className="shrink-0 px-1 text-xs text-muted-foreground">{timeLabel}</time>
  ) : null;
  const hasActions = Boolean(onInspectRequests || metadata || time || onCopy || onFork || onRetry || onEdit || onSaveAsSkill || memoryLabel);
  if (!hasActions) {
    return null;
  }
  return (
    <div
      data-chat-message-actions
      data-app-tooltip-placement={preferTooltipBelow ? "below" : undefined}
      className={cn(
        "order-last flex items-center gap-1 px-1 text-muted-foreground",
        align === "right" ? "justify-end" : "justify-start",
        memoryExpanded && "flex-wrap",
      )}
    >
      {align === "right" ? time : null}
      {metadata}
      {onCopy ? (
        <MessageCopyButton onCopy={onCopy} className="text-muted-foreground hover:text-foreground" />
      ) : null}
      {onFork ? (
        <button type="button"
          className="flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground hover:bg-muted hover:text-foreground"
          data-app-tooltip={t("chat.forkFromMessage")} aria-label={t("chat.forkFromMessage")} onClick={onFork}>
          <GitFork className="h-3.5 w-3.5" />
        </button>
      ) : null}
      {onSaveAsSkill ? (
        <button
          type="button"
          className="flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground hover:bg-muted hover:text-foreground"
          onClick={onSaveAsSkill}
          data-app-tooltip={t("workspace.saveOperationAsSkill")}
          aria-label={t("workspace.saveOperationAsSkill")}
          data-vrcforge-save-operation-as-skill
          data-vrcforge-save-operation-tool={saveOperationTool || ""}
          data-vrcforge-save-operation-client-turn={saveOperationClientTurnId || ""}
        >
          <FilePlus2 className="h-3.5 w-3.5" />
        </button>
      ) : null}
      {onRetry ? (
        <button
          type="button"
          className="flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground hover:bg-muted hover:text-foreground"
          onClick={onRetry}
          data-app-tooltip={t("chat.retryMessage")}
          aria-label={t("chat.retryMessage")}
        >
          <RotateCcw className="h-3.5 w-3.5" />
        </button>
      ) : null}
      {onEdit ? (
        <button
          type="button"
          className="flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground hover:bg-muted hover:text-foreground"
          onClick={onEdit}
          data-app-tooltip={t("chat.editMessage")}
          aria-label={t("chat.editMessage")}
        >
          <Pencil className="h-3.5 w-3.5" />
        </button>
      ) : null}
      {memoryUsage?.length ? (
        <button
          type="button"
          className="flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          onClick={() => setMemoryExpanded((expanded) => !expanded)}
          data-app-tooltip={memoryLabel}
          aria-label={memoryLabel}
          aria-expanded={memoryExpanded}
          aria-controls={memoryPanelId}
        >
          <Brain className="h-3.5 w-3.5" aria-hidden="true" />
        </button>
      ) : null}
      {onInspectRequests && <button type="button" data-vrcforge-inspect-requests
        className="flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring"
        onClick={onInspectRequests} aria-haspopup="dialog" aria-label={t("requestDetails.title")}
        data-app-tooltip={t("requestDetails.title")}>
        <Code2 className="h-3.5 w-3.5" aria-hidden="true" />
      </button>}
      {align === "left" ? time : null}
      {memoryUsage?.length ? (
        <div id={memoryPanelId} hidden={!memoryExpanded} className="min-w-0 basis-full">
          {memoryExpanded ? (
            <div data-chat-memory-panel className="w-fit max-w-full rounded-md border border-border bg-muted/40 px-3 py-2 text-xs">
              <p className="font-medium text-foreground">{memoryLabel}</p>
              <ul className="mt-1 list-disc space-y-1 pl-4 [overflow-wrap:anywhere]">
                {memoryUsage.map(({ id, text }) => <li key={id} className="whitespace-pre-wrap">{text}</li>)}
              </ul>
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

export function MessageDateSeparator({ timestamp }: { timestamp?: string | number }) {
  const label = formatMessageDateSeparator(timestamp, i18n.language);
  if (!label) return null;
  return (
    <div className="flex items-center gap-3 py-1 text-2xs text-muted-foreground" data-chat-date-separator>
      <div className="h-px flex-1 bg-border/60" />
      <time dateTime={typeof timestamp === "number" ? new Date(timestamp).toISOString() : timestamp} className="shrink-0 px-1" data-chat-message-date>
        {label}
      </time>
      <div className="h-px flex-1 bg-border/60" />
    </div>
  );
}
