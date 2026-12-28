import { approvalIdFromResponse } from "../../lib/runtime-parsing";
import { Loader2 } from "lucide-react";
import { useCallback, useMemo, useState, type ComponentProps, type Ref, type RefObject } from "react";
import { useTranslation } from "react-i18next";
import type { AgentApproval, AgentRuntimeResponse } from "../../lib/api";
import type { ConversationItem } from "../../lib/chat-types";
import { questionContinuationDisplay } from "../../hooks/use-runtime-turn-continuation";
import { BackgroundGoalCatchUpCard } from "./background-goal-catch-up-card";
import { ProviderRequestDetails, type InspectorScope } from "./provider-request-details";
import { ChatPackageProgress } from "./chat-package-progress";
import { groupChildContinuations } from "../../lib/subagent-ui";
import { ConversationCard, MessageDateSeparator, StreamingPhaseStatus } from "./conversation-card";
import { approvalReceiptStatus, SharedTurnProcessHeader, type SharedTurnProcess } from "./conversation-timeline";
import { SessionHandoffCard } from "./session-handoff-card";
import { ChatForkBoundary } from "./chat-fork-boundary";
import { matchPathToSkillRuntimeOperation, type PathToSkillOperationSummary } from "../../lib/path-to-skill-context";
import type { HistoryTimelinePage } from "../../hooks/use-chat-history-timeline";
import { conversationItemRenderKey, isStoppedRuntimeResponse } from "../../lib/conversation-utils";
import type { AttachmentPayloadVault } from "../../lib/attachment-payloads";
import { conversationRoundDateSeparators } from "../../lib/message-time";
import { projectConversationTasks } from "../../lib/chat-task-projection";
import { runtimePendingQuestionId } from "../../lib/chat-timeline-presentation";
import { projectConversationLayoutBlocks, type ChatProcessRound } from "../../lib/chat-process-rounds";
import type { TranscriptViewportHandle } from "./chat-transcript-viewport";
import { ReasoningExpansion, type ReasoningView } from "./reasoning-block";
import { ChatHistoryViewport } from "./chat-history-viewport";
import { useChatTurnMarkers } from "./use-chat-turn-markers";
import { isExternalRuntimeStream } from "../../lib/runtime-stream-owner";
import { isHiddenHistoryItem } from "../../hooks/use-chat-history-pages";
import { automaticTurnWaitStage, hasEndedTurn, isActiveRuntimeRunStatus, runtimeTurnActivityStatus } from "../../lib/runtime-run-status";
import type { ReactNode } from "react";
import { ChatApproval, type ApprovalDecisions } from "./chat-approval";
import type { HistoryView } from "./chat-presentation";
import type { useMessageEdit } from "../../hooks/use-message-edit";
import type { useBackgroundGoalRuns } from "../../features/attention/use-background-goal-runs";

// A pending approval may already have a durable receipt. Keep its progress
// local to the decision instead of reopening that settled stream.
function ApprovalExecutionStatus({ approval }: { approval: AgentApproval }) {
  const [startedAt] = useState(() => new Date().toISOString());
  return <StreamingPhaseStatus item={{ type: "streaming", id: approval.id, clientTurnId: approval.id,
    text: "", phase: "running_tool", runningTool: approval.targetTool, phaseStartedAt: startedAt }} />;
}

export function historyGoalRecaps(chatId: string, { state, onCatchUpRendered, onProviderWarningsRendered, dismissCatchUp }:
  ReturnType<typeof useBackgroundGoalRuns>) {
  return {
    backgroundGoalDeliveries: chatId ? (state?.recent || []).filter(delivery => delivery.chatId === chatId) : [],
    backgroundGoalProviderWarnings: state?.providerWarnings || [],
    onBackgroundGoalCatchUpRendered: onCatchUpRendered,
    onBackgroundGoalProviderWarningsRendered: onProviderWarningsRendered,
    onBackgroundGoalCatchUpDismiss: dismissCatchUp,
  };
}

export function historyEditing({
  editingMessage, editConversationMessage, cancelMessageEdit, updateEditingMessageText,
  removeEditingMessageAttachment, saveMessageEdit, retryConversationItem, editSaveDisabledReason,
}: Omit<ReturnType<typeof useMessageEdit>, "editPendingConversationTurn">) {
  return {
    editingText: editingMessage?.draftText || "",
    editingAttachments: editingMessage?.draftAttachments || [],
    editSaveDisabledReason,
    onEditItemChangeText: updateEditingMessageText,
    onEditItemRemoveAttachment: removeEditingMessageAttachment,
    onRetryItem: retryConversationItem,
    onEditItem: editConversationMessage,
    onEditItemSave: saveMessageEdit,
    onEditItemCancel: cancelMessageEdit,
  };
}

export function ChatHistory({
  view, handoff, hasQueue,
  projectPromptTitle,
  conversationPending,
  conversationPendingMessage,
  chatNavigationTurns,
  onLoadNavigationTurn,
  onPreviewNavigationTurn,
  historyTimelinePageFor,
  hasNewerHistory = false,
  sending,
  developerOptionsEnabled,
  onOpenSubAgent,
  attachmentPayloads,
  backgroundGoalDeliveries,
  backgroundGoalProviderWarnings,
  onBackgroundGoalCatchUpRendered,
  onBackgroundGoalProviderWarningsRendered,
  onBackgroundGoalCatchUpDismiss,
  onOpenChatById,
  lookupChatTitle,
  forkedFromChatId,
  forkSourceTitle,
  forkPointMessageId,
  deepLinkAnchor,
  onDeepLinkAnchorMissing,
  onBeginReading,
  onRevealConversationItem,
  onForkItem,
  conversationEndRef,
  conversationViewportRef,
  onConversationMouseUp,
  onConversationScroll,
  showScrollToBottom,
  onScrollToBottom,
  pendingApprovalForResponse,
  approvalActions,
  latestRetryableItemId,
  latestEditableUserItemId,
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
  onSaveOperationAsSkill,
  onRequestWardrobeCoverageReview,
  onAcceptHandoff,
  onDismissHandoff,
  onPauseHandoff,
  onResumeHandoff,
  onReplyHandoff,
  handoffBusyId,
}: ApprovalDecisions & ReturnType<typeof historyEditing> & ReturnType<typeof historyGoalRecaps> & {
  view: HistoryView;
  handoff?: ReactNode;
  hasQueue: boolean;
  projectPromptTitle: string;
  conversationPending?: boolean;
  conversationPendingMessage?: string;
  chatNavigationTurns?: () => {id: string; preview: string}[] | undefined;
  onLoadNavigationTurn?: ComponentProps<typeof ChatHistoryViewport>["onLoadTurn"];
  onPreviewNavigationTurn?: ComponentProps<typeof ChatHistoryViewport>["onPreviewTurn"];
  historyTimelinePageFor?: (item: ConversationItem) => HistoryTimelinePage | undefined;
  hasNewerHistory?: boolean;
  sending: boolean;
  developerOptionsEnabled?: boolean;
  onOpenSubAgent?: (taskId: string) => void;
  attachmentPayloads?: AttachmentPayloadVault;
  onOpenChatById?: (chatId: string) => void;
  lookupChatTitle?: (chatId: string) => string | undefined;
  forkedFromChatId?: string;
  forkSourceTitle?: string;
  forkPointMessageId?: string;
  deepLinkAnchor?: { chatId: string; messageId: string; sequence: number };
  onDeepLinkAnchorMissing?: () => void;
  onBeginReading: ComponentProps<typeof ChatHistoryViewport>["onBeginReading"];
  onRevealConversationItem: ComponentProps<typeof ChatHistoryViewport>["onRevealConversationItem"];
  onForkItem?: (itemId: string) => void;
  conversationEndRef: Ref<HTMLDivElement>;
  conversationViewportRef?: RefObject<TranscriptViewportHandle>;
  onConversationMouseUp: () => void;
  onConversationScroll: (scrollElement: HTMLDivElement, edge?: "older" | "newer") => void;
  showScrollToBottom: boolean;
  onScrollToBottom: () => void;
  pendingApprovalForResponse: (response: AgentRuntimeResponse) => AgentApproval | null;
  latestRetryableItemId: string;
  latestEditableUserItemId: string;
  onCopyItem: (item: ConversationItem) => Promise<boolean>;
  onOpenDoctor: () => void;
  onSaveOperationAsSkill: (summary: PathToSkillOperationSummary) => void;
  onRequestWardrobeCoverageReview?: (message: string) => Promise<boolean>;
  onAcceptHandoff?: (handoffId: string) => void;
  onDismissHandoff?: (handoffId: string) => void;
  onPauseHandoff?: (handoffId: string) => void;
  onResumeHandoff?: (handoffId: string) => void;
  onReplyHandoff?: (handoffId: string, text: string) => void;
  handoffBusyId?: string;
}) {
  const { t } = useTranslation();
  const {
    conversationRenderScope, hasHistory, readOnlyHistory, resourceImageEndpoint, resourceChatId, resourceProjectPath,
    runtimeRuns, runtimeSessionId, subAgentTasks, editingItemId, activeSubAgentEvents,
    conversationItems, processRounds, steeringProjection, projectedAgentQuestions, retiredLoopPauses,
    turnOrigins, isLiveTurn, questionOwnership, pendingQuestionsByOrigin,
    inlineActionQuestionIds, blockingQuestionIds, renderQuestionEntry, approvalsByOrigin, approvalReveal,
  } = view;
  const childThreads = useMemo(() => new Map((subAgentTasks || []).map(task =>
    [task.id, task.childSessionId || task.id])), [subAgentTasks]);
  const stableResourceImageContext = useMemo(() => (
    !readOnlyHistory && resourceImageEndpoint && resourceChatId && resourceProjectPath
      ? { endpoint: resourceImageEndpoint, chatId: resourceChatId, projectPath: resourceProjectPath }
      : undefined
  ), [readOnlyHistory, resourceImageEndpoint, resourceChatId, resourceProjectPath]);
  const sharedRounds = useMemo(() => new WeakMap<ChatProcessRound, {
    header: SharedTurnProcess; segments: SharedTurnProcess[];
  }>(), [conversationRenderScope, childThreads]);
  const [inspectedRequestScope, setInspectedRequestScope] = useState<InspectorScope>();
  const inspectorKey = developerOptionsEnabled && !readOnlyHistory && resourceImageEndpoint && resourceChatId
    ? JSON.stringify([conversationRenderScope, resourceImageEndpoint, resourceChatId, resourceProjectPath, runtimeSessionId])
    : undefined;
  if (inspectedRequestScope && inspectedRequestScope.key !== inspectorKey) setInspectedRequestScope(undefined);
  const [answerSpace, setAnswerSpace] = useState<{ key: string; height: number }>();
  const reasoningExpansion = useMemo(() => new Map<string, ReasoningView>(), [conversationRenderScope]);
  const [expandedProcesses, setExpandedProcesses] = useState<Record<string, boolean>>({});
  const packageTurns = new Set<string>();
  if (!readOnlyHistory && runtimeSessionId) {
    for (const item of conversationItems) {
      if (item.forkInherited || (item.type !== "agent" && item.type !== "streaming")) continue;
      const owner = item.type === "streaming" ? item.sessionId : item.response.sessionId || item.response.session_id;
      const turn = item.type === "streaming" ? item.clientTurnId : item.response.clientTurnId;
      if (turn && (!owner || owner === runtimeSessionId) && turnOrigins.get(turn) === item && isLiveTurn(item)
          && (item.type !== "streaming" || !item.stopRequested)) packageTurns.add(turn);
    }
  }
  const historyInteraction = readOnlyHistory ? { inert: "" } : undefined;
  const expandProcess = useCallback((key: string, open = true) => setExpandedProcesses(current => ({ ...current, [key]: open })), []);
  const indexedNavigation = useMemo(() => chatNavigationTurns?.(), [chatNavigationTurns]);
  const { navigationMarkers, steeringAnchorsByOwner, steeringReveal } = useChatTurnMarkers(
    conversationItems, conversationRenderScope, indexedNavigation, steeringProjection, processRounds,
  );
  const taskProjection = useMemo(() => projectConversationTasks(conversationItems, steeringProjection.initialUsersByTurnId, projectedAgentQuestions, processRounds), [conversationItems, steeringProjection, projectedAgentQuestions, processRounds]);
  const roundDateSeparators = useMemo(() => conversationRoundDateSeparators(conversationItems, steeringProjection.initialUsersByTurnId, projectedAgentQuestions, taskProjection), [conversationItems, steeringProjection, projectedAgentQuestions, taskProjection]);
  const layoutBlocks = useMemo(() => projectConversationLayoutBlocks(conversationItems, processRounds), [conversationItems, processRounds]);
  const messageActions = (item: ConversationItem) => ({
    canRetry: !item.forkInherited && !sending && !hasQueue && item.id === latestRetryableItemId,
    canEdit: !item.forkInherited && item.id === latestEditableUserItemId,
    editing: !item.forkInherited && editingItemId === item.id,
    editingText, editingAttachments,
    editSaveDisabledReason: editSaveDisabledReason || (sending || hasQueue ? t("chat.cannotActionWhileRunning") : ""),
    onEditTextChange: onEditItemChangeText, onEditAttachmentRemove: onEditItemRemoveAttachment,
    onCopyItem, onRetryItem, onEditItem, onEditItemSave, onEditItemCancel,
  });

  function renderHistoryRows() {
    const conversationItemKeyOccurrences = new Map<string, number>();
    const shownStandaloneQuestionIds = new Set<string>();
    const renderedInitialUserIds = new Set<string>();
    const renderInitialUserNode = (initialUser: Extract<ConversationItem, { type: "user" }>) => {
      if (renderedInitialUserIds.has(initialUser.id)) return null;
      renderedInitialUserIds.add(initialUser.id);
      return (
        <div data-chat-nav-anchor={conversationItemRenderKey(initialUser, conversationRenderScope, conversationItemKeyOccurrences)} data-conversation-item-id={initialUser.id} data-turn-initial-user>
          <ConversationCard
            item={initialUser}
            onOpenChatById={onOpenChatById}
            lookupChatTitle={lookupChatTitle}
            attachmentPayloads={attachmentPayloads}
            {...messageActions(initialUser)}
          />
        </div>
      );
    };
    const latest = hasNewerHistory ? undefined : [...conversationItems].reverse().find(item =>
      item.type === "agent" || item.type === "streaming" || item.type === "user" || item.type === "error");
    const reserveAnswerSpace = (key: string, actions: HTMLElement) => {
      // Keep the viewport bottom in range while a shorter receipt replaces the card,
      // capped to visible space below the action block so tall scrolled cards leave no void.
      const section = actions.parentElement;
      const scroller = section?.closest<HTMLElement>("[data-chat-history-scroll]");
      if (!section || !scroller || !scroller.scrollTop) return;
      const scrollerRect = scroller.getBoundingClientRect();
      const sectionRect = section.getBoundingClientRect();
      const actionsRect = actions.getBoundingClientRect();
      if (actionsRect.top < scrollerRect.top - 1) {
        setAnswerSpace(undefined);
        return;
      }
      const maxHeight = Math.round(actionsRect.top - sectionRect.top + Math.max(0, scrollerRect.bottom - actionsRect.top));
      setAnswerSpace({ key, height: Math.min(section.offsetHeight, maxHeight) });
    };
    const buildRoundSharedProcess = (round: ChatProcessRound, managedByContainer: boolean) => {
      const last = round.last;
      const response = last.type === "agent" ? last.response : undefined;
      const waiting = Boolean(response && automaticTurnWaitStage(response, subAgentTasks || [], runtimeRuns));
      const approvals = round.members.flatMap(member => approvalsByOrigin.get(member) || []);
      const executing = approvals.some(approval => approvalActions[approval.id] === "approve");
      const waitingForApproval = !executing && (approvals.length > 0
        || (last.type === "streaming" && last.phase === "waiting_for_approval"));
      const reason = response?.plan.completionGate?.reason;
      const ended = response && (response.plan.hardError || hasEndedTurn(response));
      const continuing = !readOnlyHistory && last === latest
        && (reason === "question_pending" || reason === "approval_pending");
      const questionId = continuing && response && runtimePendingQuestionId(response);
      const waitingForUser = !ended && Boolean(
        (questionId && (questionOwnership.pendingPromptQuestionIds.has(questionId)
          || !questionOwnership.suppressedNoticeQuestionIds.has(questionId)))
        || pendingQuestionsByOrigin.get(last)?.some(q => blockingQuestionIds.has(q.questionId)));
      const live = !ended && (isLiveTurn(last) || waiting || continuing);
      const open = live || waiting || waitingForUser || waitingForApproval
        || (expandedProcesses[round.key] ?? Boolean(response && isStoppedRuntimeResponse(response)));
      let shared = sharedRounds.get(round);
      if (!shared || shared.header.open !== open || shared.header.live !== live
        || shared.header.waiting !== waiting || shared.header.waitingForUser !== waitingForUser
        || shared.header.waitingForApproval !== waitingForApproval || shared.header.managedByContainer !== managedByContainer) {
        const header: SharedTurnProcess = {
          first: true, last: false, live, open, waiting, failures: round.failures, elapsedSeconds: round.elapsedSeconds,
          childThreads,
          childGroups: groupChildContinuations(round.members, childThreads, steeringProjection.messagesByTurn),
          waitingForUser, waitingForApproval,
          liveStartedAt: live ? round.liveStartedAt : undefined, managedByContainer,
          onOpenChange: expandProcess.bind(null, round.key),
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
        deferPendingQuestionCards?: boolean;
      },
    ) => {
      if (isHiddenHistoryItem(item)) return null;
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
            data-fork-inherited={item.forkInherited || undefined}
            data-initial-handoff={item.initialHandoff || undefined}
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
      const approval = !readOnlyHistory && liveAgent && !approvalsByOrigin.has(item)
        ? pendingApprovalForResponse(item.response) : null;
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
      const automaticWait = item.type === "agent" && (!round || item === round.last)
        ? automaticTurnWaitStage(item.response, subAgentTasks || [], runtimeRuns) : null;
      const sharedProcess = options?.roundSharedProcess ?? (round ? buildRoundSharedProcess(round, false)
        .segments[round.members.indexOf(item as ChatProcessRound["members"][number])] : undefined);
      const historyPage = readOnlyHistory ? undefined : historyTimelinePageFor?.(item);
      // A late receipt can replace the local Stop item and change its history page.
      const stopped = item.type === "agent" && isStoppedRuntimeResponse(item.response);
      const questionPreparing = questionRuntime
        && (runtimeActive === undefined || questionRuntime.runtimeContinuation?.status === "queued");
      const initialUser = !options?.suppressInitialUser && turnId ? steeringProjection.initialUsersByTurnId.get(turnId) : undefined;
      const initialNode = initialUser ? renderInitialUserNode(initialUser) : undefined;
      const capturedOperation = !item.forkInherited && item.type === "agent"
        ? matchPathToSkillRuntimeOperation(item.response, runtimeRuns)
        : null;
      const forkOwnerTurnId = item.type === "agent" ? turnId || item.response.turnId || item.response.turn_id : undefined;
      const approvalId = item.type === "agent" && item.response.plan.completionGate?.reason === "approval_pending"
        ? approvalIdFromResponse(item.response) : "";
      const decision = approvalId && !approvalsByOrigin.has(item) ? approvalReceiptStatus(runtimeRuns, approvalId) : undefined;
      const paused = Boolean(sharedProcess?.waitingForUser || sharedProcess?.waitingForApproval);
      return (
        <div key={renderKey} data-chat-viewport-mounted
          data-chat-nav-anchor={renderKey} data-conversation-item-id={item.id}
          data-fork-inherited={item.forkInherited || undefined}
          {...historyInteraction}
          tabIndex={item.type === "agent" ? -1 : undefined}
          className={item.type === "agent" ? "rounded-md focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-ring" : undefined}
          data-chat-task={taskId} data-chat-task-continuation={taskContinuation || undefined}>
          {!options?.suppressTopBoundaries && itemIndex === firstOwnItem ? forkBoundary : null}
          {roundStartedAt !== undefined ? <MessageDateSeparator timestamp={roundStartedAt} /> : null}
          <ConversationCard
            item={item}
            developerOptionsEnabled={developerOptionsEnabled}
            onInspectRequests={inspectorKey && resourceImageEndpoint && resourceChatId && turnSessionId && turnId
              && !item.forkInherited && item.type === "agent" && (!round || round.last === item)
              && (!item.response.sessionId && !item.response.session_id || (item.response.sessionId || item.response.session_id) === turnSessionId)
              ? () => setInspectedRequestScope({
                key: inspectorKey, endpoint: resourceImageEndpoint, chatId: resourceChatId,
                projectPath: resourceProjectPath || "", sessionId: turnSessionId,
                clientTurnIds: [...new Set((round?.members ?? [item]).flatMap(member => {
                  const run = member.type === "agent" ? member.response : member;
                  return run.clientTurnId && !member.forkInherited ? [run.clientTurnId] : [];
                }))],
              }) : undefined}
            sharedProcess={sharedProcess}
            childThreads={childThreads}
            historyTimelinePage={historyPage}
            processOpen={expandedProcesses[renderKey]}
            onProcessOpenChange={open => expandProcess(renderKey, open)}
            timelineQuestions={turnId ? steeringProjection.questionMessages.get(turnId) : undefined}
            activeSubAgentEvents={activeSubAgentEvents}
            automaticWait={automaticWait}
            retiredLoopPause={item.type === "agent" && Boolean(turnId) && retiredLoopPauses.has(turnId)}
            onOpenSubAgent={onOpenSubAgent}
            runtimeActive={stopped ? false : itemRuntimeActive}
            questionAlreadyShown={questionAlreadyShown}
            suppressedQuestionNoticeIds={questionOwnership.suppressedNoticeQuestionIds}
            streamingStatus={item.type === "streaming" ? {
              preparing: Boolean(questionPreparing),
              suppressed: (paused || approvalsByOrigin.get(item)?.some(a => approvalActions[a.id] === "approve"))
                && sharedProcess?.managedByContainer,
              waitingForUser: paused,
            } : undefined}
            pendingQuestions={item.forkInherited ? undefined : pendingQuestionsByOrigin.get(item)}
            deferPendingQuestionCards={options?.deferPendingQuestionCards}
            waitingForUser={Boolean(sharedProcess?.last && sharedProcess.waitingForUser && !options?.deferPendingQuestionCards)}
            inlineActionQuestionIds={inlineActionQuestionIds}
            renderQuestionEntry={renderQuestionEntry}
            onOpenChatById={onOpenChatById}
            lookupChatTitle={lookupChatTitle}
            interleavedUserMessages={item.type === "agent" || item.type === "streaming" ? steeringProjection.messagesByTurn.get(item) : undefined}
            steeringNavAnchorKeys={steeringAnchorsByOwner.get(renderKey)}
            steeringRevealSequence={steeringReveal?.ownerKey === renderKey ? steeringReveal.sequence : undefined}
            initialUserContent={initialNode}
            chatResourceImageContext={stableResourceImageContext}
            attachmentPayloads={attachmentPayloads}
            approval={approval}
            hidePendingApproval={!liveAgent || approvalsByOrigin.has(item)}
            approvalAction={approval ? approvalActions[approval.id] : undefined}
            approvalRuns={runtimeRuns}
            {...messageActions(item)}
            onForkItem={item.type === "agent" && (!forkOwnerTurnId || turnOrigins.get(forkOwnerTurnId) === item) ? onForkItem : undefined}
            onApprove={onApprove}
            onReject={onReject}
            onModifyApproval={onModifyApproval}
            onOpenDoctor={onOpenDoctor}
            saveOperationSummary={capturedOperation?.summary}
            saveOperationTool={capturedOperation?.tool}
            onSaveOperationAsSkill={onSaveOperationAsSkill}
            onRequestWardrobeCoverageReview={item.type === "agent" && !item.forkInherited && (!round || round.last === item) && !readOnlyHistory
              ? onRequestWardrobeCoverageReview : undefined}
          />
          {decision ? <div className="mt-3 truncate rounded-lg bg-muted/30 px-2 py-1 text-xs text-muted-foreground" data-chat-approval-decision={approvalId}>
            {t("approval.requestTitle")} · {t(decision)}
          </div> : null}
          {runtimeSessionId && turnId && packageTurns.has(turnId) && turnOrigins.get(turnId) === item && (
            <ChatPackageProgress key={JSON.stringify([conversationRenderScope, runtimeSessionId, turnId])}
              sessionId={runtimeSessionId} clientTurnId={turnId} soleTurn={packageTurns.size === 1} />
          )}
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
      const roundPendingQuestions = [...new Map(block.round.members.flatMap(member => pendingQuestionsByOrigin.get(member) || [])
        .map(question => [question.questionId, question])).values()];
      const roundApprovals = block.round.members.flatMap(member => approvalsByOrigin.get(member) || []);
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
          style={roundHeaderProcess.live && block.round.last === latest && answerSpace?.key === block.round.key
            ? { minHeight: answerSpace.height } : undefined}
        >
          {firstEntry.index === firstOwnItem ? forkBoundary : null}
          {firstRoundStartedAt !== undefined ? <MessageDateSeparator timestamp={firstRoundStartedAt} /> : null}
          {firstInitialUser ? renderInitialUserNode(firstInitialUser) : null}
          <SharedTurnProcessHeader process={roundHeaderProcess} />
          <div className="space-y-3" data-chat-process-round-rail>
            {block.entries.map((entry, entryPos) => renderConversationEntry(entry.item, entry.index, {
              roundSharedProcess: entry.segmentIndex !== undefined
                ? shared.segments[entry.segmentIndex] : undefined,
              deferPendingQuestionCards: entry.segmentIndex !== undefined && (roundPendingQuestions.length > 0 || roundHeaderProcess.waitingForUser),
              suppressInitialUser: entryPos === 0,
              suppressTopBoundaries: entryPos === 0,
            }))}
          </div>
          {roundPendingQuestions.length || roundApprovals.length || roundHeaderProcess.waitingForApproval || roundHeaderProcess.waitingForUser ? (
            <div className="space-y-1" data-chat-round-pending-actions
              onClickCapture={event => {
                // Opening the composer leaves the question in place.
                const button = event.target instanceof Element && event.target.closest("button");
                if (button && !button.closest("[data-chat-answer-question]")) {
                  reserveAnswerSpace(block.round.key, event.currentTarget);
                }
              }}
              onSubmitCapture={event => reserveAnswerSpace(block.round.key, event.currentTarget)}>
              {roundPendingQuestions.map(question => renderQuestionEntry(question, true))}
              <ChatApproval approvalBlocks={roundApprovals} approvalActions={approvalActions}
                hasLiveApproval approvalReveal={approvalReveal} approvalDisabled={sending}
                onApprove={onApprove} onReject={onReject} onModifyApproval={onModifyApproval} />
              {roundApprovals.filter(a => approvalActions[a.id] === "approve").map(a =>
                <ApprovalExecutionStatus key={a.id} approval={a} />)}
              {roundHeaderProcess.waitingForUser || roundHeaderProcess.waitingForApproval ? (
                <div className="px-1 text-chat-detail text-muted-foreground" data-chat-awaiting-user data-chat-current-activity
                  data-vrcforge-streaming-phase={roundHeaderProcess.waitingForApproval ? "waiting_for_approval" : "waiting_for_user"} role="status">
                  <span className="chat-current-activity__label">{t("chat.runtimePhase.waitingForUser")}</span>
                </div>
              ) : null}
            </div>
          ) : null}
        </section>
      );
    });
    return blockElements.flatMap((element, index) => {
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
  }

  const forkBoundary = forkedFromChatId ? (
    <ChatForkBoundary parentId={forkedFromChatId} forkPointMessageId={forkPointMessageId} onOpenParent={onOpenChatById}
      parentTitle={lookupChatTitle?.(forkedFromChatId) || forkSourceTitle || forkedFromChatId} />
  ) : null;
  const firstOwnItem = forkBoundary ? conversationItems.findIndex((item) => !item.forkInherited && !isHiddenHistoryItem(item)) : -1;
  return !hasHistory ? (
    <div className="flex min-h-0 flex-1 items-center justify-center overflow-auto p-5 md:p-8" data-empty-chat-content>
      <div className="w-full max-w-3xl">
        {forkBoundary}
        {conversationPending ? (
          <div role="status" data-chat-transcript-loading className="mx-auto max-w-2xl space-y-4 text-sm text-muted-foreground">
            <div className="flex items-center gap-2"><Loader2 className="h-4 w-4 animate-spin motion-reduce:animate-none" aria-hidden="true" />{conversationPendingMessage || t("common.loading")}</div>
            <div aria-hidden="true" className="space-y-3 motion-safe:animate-pulse"><div className="h-4 w-3/4 rounded bg-muted" /><div className="h-4 w-full rounded bg-muted" /><div className="h-4 w-1/2 rounded bg-muted" /></div>
          </div>
        ) : projectPromptTitle ? <h1 className="mb-5 text-center text-2xl font-semibold tracking-normal">{projectPromptTitle}</h1> : null}
        {handoff && <div className="mb-3">{handoff}</div>}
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
    <>
    <ReasoningExpansion.Provider value={reasoningExpansion}>
    <ChatHistoryViewport
      scopeKey={conversationRenderScope} markers={navigationMarkers}
      onLoadTurn={onLoadNavigationTurn} onPreviewTurn={onPreviewNavigationTurn}
      deepLinkAnchor={conversationPending ? undefined : deepLinkAnchor}
      onBeginReading={(navigation, title, input) => {
        if (answerSpace && input !== "release") setAnswerSpace(undefined);
        onBeginReading(navigation, title, input);
      }}
      onDeepLinkAnchorMissing={onDeepLinkAnchorMissing} onRevealConversationItem={onRevealConversationItem}
      conversationEndRef={conversationEndRef} conversationViewportRef={conversationViewportRef}
      onConversationMouseUp={readOnlyHistory ? undefined : onConversationMouseUp}
      onConversationScroll={onConversationScroll} showScrollToBottom={showScrollToBottom}
      onScrollToBottom={onScrollToBottom} footer={firstOwnItem < 0 ? forkBoundary : null}
      header={
        <BackgroundGoalCatchUpCard
          deliveries={backgroundGoalDeliveries}
          providerWarnings={backgroundGoalProviderWarnings}
          onRendered={readOnlyHistory ? undefined : onBackgroundGoalCatchUpRendered}
          onProviderWarningsRendered={readOnlyHistory ? undefined : onBackgroundGoalProviderWarningsRendered}
          onDismiss={onBackgroundGoalCatchUpDismiss}
        />
      }
      rows={renderHistoryRows()}
    />
    </ReasoningExpansion.Provider>
    {inspectedRequestScope && inspectedRequestScope.key === inspectorKey &&
      <ProviderRequestDetails scope={inspectedRequestScope} onClose={() => setInspectedRequestScope(undefined)} />}
    </>
  );
}
