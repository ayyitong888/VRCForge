import { chatModelName } from "../../lib/chat-model-name";
import { AlertTriangle, Bot, Check, ChevronDown, ChevronRight, CircleStop, Clock, Eye, Hand, ListChecks, Pencil, TerminalSquare, Wrench } from "lucide-react";
import { createContext, Fragment, ReactNode, useContext, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import i18n from "../../i18n";
import { presentApproval } from "../../lib/approval-presentation";
import type { AgentApproval, AgentRuntimeResponse, AgentRuntimeRun, AgentShellResult, AgentSkillResult, RuntimeToolPagination } from "../../lib/api";
import {
  buildTimelinePresentation,
  hasDurableExecutionEvents,
  isFinalAssistantTimelineEvent,
  isFinalAssistantPresentationEntry,
  isRuntimeAssistantEvent,
  isStepKindAnswer,
  isToolDirectoryInvocation,
  legacyCancelledPlanPlaceholder,
  materializeRuntimeTimeline,
  pendingApprovalFromReceipt,
  pairRuntimeInvocationResults,
  publicFinalDialogue,
  subAgentTimelineTaskId,
  timelineInvocationDisplayLabel,
  toolOperationDisplayKey,
  type RuntimeDisplayResponse,
  type RuntimeTerminalNotice,
  type TimelineBatchKind,
  type TimelineInvocation,
  type TimelinePresentationEntry,
} from "../../lib/chat-timeline-presentation";
import type { ApprovalActionState, ChatTimelineEvent, ConversationItem } from "../../lib/chat-types";
import { normalizeRuntimeOutputTruncation, normalizeRuntimePauseStatus } from "../../lib/chat-streaming";
import { formatPayload, isCancelledRuntimeResponse, isStoppedRuntimeResponse } from "../../lib/conversation-utils";
import { isAgentShellResult } from "../../lib/runtime-parsing";
import { automaticTurnWaitStage, isInterruptedRuntimeTurn, type AutomaticWaitStage } from "../../lib/runtime-run-status";
import { formatLocalMessageTime } from "../../lib/message-time";
import { displaySubAgentStatus, formatSubAgentRouteLabel, subAgentRoleLabel, subAgentStatusTone } from "../../lib/subagent-ui";
import { cn } from "../../lib/utils";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";
import { DataLine } from "../ui/data-line";
import { OutputBlock } from "../ui/output-block";
import { ApprovalRevisionEditor } from "../approvals/approval-revision-editor";
import { SubAgentStartRow } from "../subagents/sub-agent-start-row";
import { ChatMarkdown } from "./chat-markdown";
import { ChatCaptureThumbnail } from "../../features/chat/media/chat-resource-image";
import { ChatImagePreview, type ChatImageSource } from "../../features/chat/media/chat-image-preview";
import { UserActionSummaryDetails } from "./agent-question-card";
import { asAgentShellResult, outcomeLabel, LoadedInvocationOutput, ToolInvocationOutput, ToolInput, ToolDiagnostics, ToolFailure, OUTFIT_INSPECTION_TOOL } from "./chat-tool-detail";
import { isStepKindError, normalizeAgentSteps, stepInvocation, type OrderedAgentStep } from "./agent-timeline-steps";

export const TimelineApprovalRuns = createContext<readonly AgentRuntimeRun[] | undefined>(undefined);

type InterleavedUserMessage = Extract<ConversationItem, { type: "user" }>;
type TimedDialogueRow = { id: string; timestamp: string; row: ReactNode; alreadyInProcess?: boolean };

export type SharedTurnProcess = {
  first: boolean;
  last: boolean;
  live: boolean;
  waiting?: boolean;
  waitingForUser?: boolean;
  waitingForApproval?: boolean;
  open: boolean;
  failures: number;
  elapsedSeconds?: number;
  liveStartedAt?: number;
  segmentIndex?: number;
  segmentCount?: number;
  managedByContainer?: boolean;
  onOpenChange: (open: boolean) => void;
};

export function buildAgentTimelineRows({
  response, durableTimeline: preparedTimeline, presentation,
  shell,
  vision,
  skill,
  write,
  approval,
  approvalAction,
  approvalRuns,
  onModifyApproval,
  planLabel,
  providerLine,
  awaitingApproval,
  waitingForUser,
  elapsedSeconds,
  hideTurnMetadata = false,
  sharedProcess,
  activeSubAgentEvents,
  automaticWait,
  questionRows,
  interleavedUserMessages = [],
  processOpen,
  historyOpen,
  onProcessOpenChange,
  renderInterleavedUserMessage,
  onOpenChatById,
  onOpenSubAgent,
  replySupplement,
  pauseSupplement,
  processSupplement,
  renderQuestionActions,
  live = false,
  t,
}: {
  response: RuntimeDisplayResponse;
  durableTimeline?: ChatTimelineEvent[];
  presentation?: ReturnType<typeof buildTimelinePresentation>;
  shell?: AgentRuntimeResponse["shell"];
  vision?: AgentRuntimeResponse["vision"];
  skill?: AgentSkillResult;
  write?: AgentRuntimeResponse["write"];
  approval?: AgentApproval | null;
  approvalAction?: ApprovalActionState;
  approvalRuns?: readonly AgentRuntimeRun[];
  onModifyApproval?: (approval: AgentApproval, revisionReason?: string, denyReasonCode?: string) => void;
  planLabel: string;
  providerLine: string;
  awaitingApproval: boolean;
  waitingForUser?: boolean;
  elapsedSeconds?: number;
  hideTurnMetadata?: boolean;
  sharedProcess?: SharedTurnProcess;
  activeSubAgentEvents?: ReadonlyMap<string, string>;
  automaticWait?: AutomaticWaitStage | null;
  questionRows?: TimedDialogueRow[];
  interleavedUserMessages?: InterleavedUserMessage[];
  processOpen?: boolean;
  historyOpen?: boolean;
  onProcessOpenChange?: (expanded: boolean) => void;
  renderInterleavedUserMessage?: (message: InterleavedUserMessage) => ReactNode;
  onOpenChatById?: (chatId: string) => void;
  onOpenSubAgent?: (taskId: string) => void;
  replySupplement?: ReactNode;
  pauseSupplement?: ReactNode;
  processSupplement?: ReactNode;
  renderQuestionActions?: (reply: string) => ReactNode;
  live?: boolean;
  t: typeof i18n.t;
}): ReactNode[] {
  const cancelled = isCancelledRuntimeResponse(response);
  const wait = automaticWait === undefined ? automaticTurnWaitStage(response, [], []) : automaticWait;
  const waitingForChild = wait === "waiting" || wait === "handoff";
  const backgroundWait = wait === "shell" || (response.plan.nextStep === "waiting_for_tool"
    && !response.plan.reason && !response.shell && response.plan.completionGate?.reason === "action_not_terminal");
  const interrupted = isInterruptedRuntimeTurn(response);
  // A legacy foreground interruption was persisted by the client from the model stream.
  const interruptedPartial = interrupted && response.continuationSource === "foreground_interrupted"
    && response.plan.nextStep === "interrupted"
    && !response.timeline?.some(event => isRuntimeAssistantEvent(event) && event.payload?.summary === response.plan.reply)
    && !response.plan.publicMessages?.length ? response.plan.reply || "" : "";
  const publicFinal = publicFinalDialogue(response);
  const pause = normalizeRuntimePauseStatus(response.plan.pauseStatus);
  const truncation = normalizeRuntimeOutputTruncation(response.plan.outputTruncation);
  if (interrupted) {
    providerLine = "";
    planLabel = "";
  }
  if (cancelled) {
    response = {
      ...response,
      steps: response.steps?.filter((step) => !isStepKindAnswer(step.kind) || step.authorRole === "model"
        || !(legacyCancelledPlanPlaceholder(response) && step.status === "cancelled" && step.summary === response.plan.reply))
        .map((step) => ["started", "running", "pending"].includes(step.status || "")
          ? { ...step, status: "interrupted" } : step),
    };
  }
  const visibleActiveChild = response.timeline?.some(
    (event) => event.kind === "subagent" && event.id && activeSubAgentEvents?.has(event.id),
  );
  const finishTurnState = (rows: ReactNode[]): ReactNode[] => interrupted ? [...rows,
    ...(interruptedPartial && !publicFinal && !response.timeline?.some((event) => event.kind === "assistant" && event.payload?.summary?.trim() === interruptedPartial) ? [
      <div key="interrupted-partial" data-agent-partial-reply className="space-y-1 px-1 text-chat-body" data-chat-quote-content>
        <ChatMarkdown text={interruptedPartial} />
      </div>,
    ] : []),
    <div key="transport-interrupted" data-agent-transport-interrupted role="status" className="flex items-center gap-1.5 px-1 text-xs text-muted-foreground">
      <AlertTriangle className="h-3.5 w-3.5" aria-hidden="true" />
      <span>{t(response.unityWriteMayHaveExecuted ? "chat.stoppedUnityWriteUnconfirmed"
        : response.dispatchStopped ? "chat.cancelled" : "chat.transportInterrupted")}</span>
    </div>,
  ] : cancelled ? [...rows,
    <div key="turn-cancelled" data-agent-turn-cancelled role="status" className="flex items-center gap-1.5 px-1 text-xs text-muted-foreground">
      <CircleStop className="h-3.5 w-3.5" aria-hidden="true" />
      <span>{t(response.unityWriteMayHaveExecuted ? "chat.stoppedUnityWriteUnconfirmed" : "chat.cancelled")}</span>
    </div>,
  ] : pause ? [...rows,
    <div key="model-turn-budget-paused" data-agent-model-turn-budget-paused role="status" className="flex items-start gap-1.5 px-1 text-xs text-muted-foreground">
      <Clock className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
      <div>
        <span>{t("chat.runtimeTerminal.modelTurnBudgetPaused", { limit: pause.limit })}</span>
        {pauseSupplement ?? (pause.canResume ? <> {t("chat.runtimeTerminal.modelTurnBudgetResume")}</> : null)}
      </div>
    </div>,
  ] : !response.terminalNotice && (waitingForChild ? !visibleActiveChild : backgroundWait) && (!sharedProcess || sharedProcess.last) ? [...rows,
    <div key="waiting-for-tool" data-agent-waiting-for-subagent={waitingForChild ? true : undefined} role="status" className="flex items-center gap-1.5 px-1 text-xs text-muted-foreground">
      <Clock className="h-3.5 w-3.5" aria-hidden="true" />
      <span>{t(wait === "handoff" ? "subagent.parentTakingOver" : waitingForChild ? "subagent.parentWaiting" : "chat.runtimePhase.toolInBackground")}</span>
    </div>,
  ] : rows;
  const finishStatusRows = (rows: ReactNode[]): ReactNode[] => [
    ...finishTurnState(rows),
    ...(response.businessNotice ? [renderRuntimeTerminalStatus(response.businessNotice, t)] : []),
    ...(response.terminalNotice ? [renderRuntimeTerminalStatus(response.terminalNotice, t)] : []),
    ...(truncation ? [
      <div key="output-truncated" data-agent-output-truncated role="status" className="flex items-start gap-1.5 px-1 text-xs text-muted-foreground">
        <AlertTriangle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        <span>{t("chat.runtimeTerminal.outputTruncationStatus", { extensions: truncation.extensions })}</span>
      </div>,
    ] : []),
  ];
  const durableTimeline = preparedTimeline ?? materializeRuntimeTimeline(response);
  const orderedSteps = normalizeAgentSteps(response.steps);
  const hasDurableExecution = hasDurableExecutionEvents(durableTimeline);
  const legacyTools = new Set(hasDurableExecution ? [] : orderedSteps.filter(({ normalizedKind, step }) =>
    ["vision", "shell", "skill", "write", "result"].includes(normalizedKind)
    && !["partial", "unknown", "rollback_failed", "blocked", "needs_user_action", "approval_pending", "awaiting_approval"].includes(step.status || "")));
  const waiting = Boolean(wait || waitingForUser || awaitingApproval || approval);
  const activityOpen = sharedProcess?.open ?? (live || waiting || (processOpen ?? isStoppedRuntimeResponse(response)));
  const visibleSteps = activityOpen || !legacyTools.size ? orderedSteps : orderedSteps.filter(entry => !legacyTools.has(entry));
  const finishRows = (rows: ReactNode[]): ReactNode[] => [
    ...finishStatusRows(rows),
    ...buildCaptureImageRows(response.steps, response.plan.reply, durableTimeline),
  ];
  const supplement = replySupplement == null ? null : <Fragment key="agent-reply-supplement">{replySupplement}</Fragment>;
  const durableRows = buildDurableTimelineRows(
    durableTimeline,
    elapsedSeconds,
    response.steps,
    {
      presentation, live,
      waiting,
      legacyTools,
      sharedProcess,
      activeSubAgentEvents,
      questionRows,
      providerLine,
      activeApprovalId: approval?.id,
      approvalRuns,
      renderElapsed: !hideTurnMetadata,
      processSupplement,
      cancelled,
      interleavedUserMessages,
      processOpen: activityOpen,
      historyOpen,
      onProcessOpenChange,
      renderInterleavedUserMessage,
      onOpenChatById,
      onOpenSubAgent,
      renderQuestionActions,
      captureText: response.plan.reply,
    },
  );
  const shouldSurfaceModelIdentity = Boolean(response.plan.plannerFailure?.code);
  const missingFinalAnswer = response.plan.reason === "native_final_answer_missing";
  if (durableRows.length || (sharedProcess && (hasDurableExecution || legacyTools.size))) {
    const rows = [...durableRows];
    if (!hasDurableExecution && visibleSteps.length) {
      rows.push(...buildAgentTimelineRowsFromSteps({
        steps: visibleSteps,
        response,
        shell,
        vision,
        skill,
        write,
        approval,
        approvalAction,
        onModifyApproval,
        providerLine,
        planLabel,
        awaitingApproval,
        elapsedSeconds,
        renderQuestionActions,
        t,
      }));
    }
    const hasDurableAssistant = durableTimeline.some(
      (event) => event.kind === "assistant" && !isRuntimeAssistantEvent(event) && Boolean(event.payload?.summary),
    );
    const hasDurableFinalAssistant = durableTimeline.some(
      (event) => isFinalAssistantTimelineEvent(event) && event.payload?.summary?.trim(),
    );
    const fallbackAnswer = publicFinal?.text;
    const hasStepAnswer = orderedSteps.some(({ step }) => isStepKindAnswer(step.kind) && step.authorRole !== "runtime");
    if (!hasDurableFinalAssistant && !hasStepAnswer) {
      if (fallbackAnswer) {
        rows.push(renderPlanReplyRow(fallbackAnswer, planLabel, renderQuestionActions?.(fallbackAnswer)));
      } else if (missingFinalAnswer && !response.terminalNotice) {
        rows.push(renderMissingFinalAnswerNotice(t));
      } else if (shouldSurfaceModelIdentity) {
        rows.push(renderPlanIdentityRow(planLabel, elapsedSeconds, t));
      }
    } else if (!fallbackAnswer && shouldSurfaceModelIdentity && planLabel && hasDurableAssistant) {
      rows.push(renderPlanIdentityRow(planLabel, elapsedSeconds, t, "assistant-model"));
    }
    return [...finishStatusRows(rows), supplement];
  }
  const legacyFallback = orderedSteps.length === 0;
  if (legacyFallback) {
    const legacyRows = buildLegacyAgentTimelineRows({
      response,
      shell,
      vision,
      skill,
      write,
      approval,
      approvalAction,
      onModifyApproval,
      planLabel,
      providerLine,
      awaitingApproval,
      elapsedSeconds,
      renderQuestionActions,
      t,
    });
    if (supplement) legacyRows.push(supplement);
    if (!hideTurnMetadata && !sharedProcess) {
      if (Number.isFinite(elapsedSeconds)) legacyRows.unshift(renderTurnElapsed(elapsedSeconds!));
      if (providerLine) legacyRows.push(renderTurnProvider(providerLine));
    }
    if (missingFinalAnswer && !response.terminalNotice) legacyRows.push(renderMissingFinalAnswerNotice(t));
    return finishRows(legacyRows);
  }

  const rows = buildAgentTimelineRowsFromSteps({
    steps: cancelled ? orderedSteps.filter(({ step }) => !isStepKindAnswer(step.kind)) : orderedSteps,
    response,
    shell,
    vision,
    skill,
    write,
    approval,
    approvalAction,
    onModifyApproval,
    providerLine,
    planLabel,
    awaitingApproval,
    elapsedSeconds,
    renderQuestionActions,
    t,
  });
  if (cancelled) {
    rows.push(...buildAgentTimelineRowsFromSteps({
      steps: orderedSteps.filter(({ step }) => isStepKindAnswer(step.kind)),
      response, shell, vision, skill, write, approval, approvalAction,
      onModifyApproval, providerLine, planLabel, awaitingApproval, elapsedSeconds, renderQuestionActions, t,
    }));
  }
  const hasAnswer = orderedSteps.some(({ step }) => isStepKindAnswer(step.kind) && step.authorRole !== "runtime");
  if (!hasAnswer) {
    const fallbackAnswer = publicFinal?.text;
    if (fallbackAnswer) {
      rows.push(renderPlanReplyRow(fallbackAnswer, planLabel, renderQuestionActions?.(fallbackAnswer)));
    } else if (missingFinalAnswer && !response.terminalNotice) {
      rows.push(renderMissingFinalAnswerNotice(t));
    } else if (shouldSurfaceModelIdentity) {
      rows.push(renderPlanIdentityRow(planLabel, elapsedSeconds, t));
    }
  }
  const fallbackRows = rows.length ? rows : buildLegacyAgentTimelineRows({
    response,
    shell,
    vision,
    skill,
    write,
    approval,
    approvalAction,
    onModifyApproval,
    planLabel,
    providerLine,
    awaitingApproval,
    elapsedSeconds,
    renderQuestionActions,
    t,
  });
  if (supplement) fallbackRows.push(supplement);
  if (!hideTurnMetadata && !sharedProcess) {
    if (Number.isFinite(elapsedSeconds)) fallbackRows.unshift(renderTurnElapsed(elapsedSeconds!));
    if (providerLine) fallbackRows.push(renderTurnProvider(providerLine));
  }
  return finishRows(fallbackRows);
}

type CaptureImage = { uri: string; angle: string };
type CaptureReceipt = { images: CaptureImage[]; timestamp?: string };

const CAPTURE_ANGLE_ORDER = ["front", "back", "side_left", "side_right", "face", "bottom"];

function captureAngleRank(angle: string): number {
  const rank = CAPTURE_ANGLE_ORDER.indexOf(angle);
  return rank < 0 ? CAPTURE_ANGLE_ORDER.length : rank;
}

function extractCaptureImages(value: unknown, seen: Set<string>, alreadyRendered = ""): CaptureImage[] {
  const result = value as { captures?: unknown[]; preview?: unknown; angle?: unknown } | undefined;
  if (!result || typeof result !== "object") return [];
  const images: CaptureImage[] = [];
  for (const capture of Array.isArray(result.captures) ? result.captures : [result]) {
    if (!capture || typeof capture !== "object") continue;
    const { preview, angle } = capture as { preview?: Record<string, unknown>; angle?: unknown };
    const uri = String(preview?.resourceUri || "");
    if (preview?.schema !== "vrcforge.scene_capture_preview.v1" || preview?.mimeType !== "image/png"
      || !/^vrcforge:\/\/scene-capture-preview\/[0-9a-f-]+\?/i.test(uri)
      || seen.has(uri) || alreadyRendered.includes(uri)) continue;
    seen.add(uri);
    images.push({ uri, angle: typeof angle === "string" ? angle.replace(/[\[\]\n]/g, " ").trim() : "" });
  }
  return images;
}

/** Fallback gallery for step-only or unattached capture records not already shown inline. */
function buildCaptureImageRows(
  steps: AgentRuntimeResponse["steps"] = [],
  alreadyRendered = "",
  events: ChatTimelineEvent[] = [],
  seen = new Set<string>(),
): ReactNode[] {
  const receipts: CaptureReceipt[] = [];
  const results = [
    ...events.filter(event => event.kind === "tool_result" && event.payload.captures?.length)
      .map(event => ({
        value: { captures: event.payload.captures },
        timestamp: event.timestamp,
      })),
    ...steps.map(step => ({
      value: step.result,
      timestamp: undefined,
    })),
  ];
  for (const { value, timestamp } of results) {
    const images = extractCaptureImages(value, seen, alreadyRendered);
    if (images.length) receipts.push({ images, timestamp });
  }
  return receipts.length ? [<CaptureImageActivity key={receipts[0].images[0].uri} receipts={receipts} />] : [];
}

function CaptureImageActivity({ receipts }: { receipts: CaptureReceipt[] }) {
  const { t, i18n } = useTranslation();
  const [expanded, setExpanded] = useState(true);
  const [preview, setPreview] = useState<ChatImageSource | null>(null);
  const angleCounts = new Map<string, number>();
  for (const { images } of receipts) {
    for (const { angle } of images) angleCounts.set(angle, (angleCounts.get(angle) || 0) + 1);
  }
  const groups = receipts.map(({ images, timestamp }, index) => {
    const heading = t("chat.captureBatch", { index: index + 1 });
    const sorted = [...images].sort((left, right) => captureAngleRank(left.angle) - captureAngleRank(right.angle));
    const labels = sorted.map(({ uri, angle }, viewIndex) => {
      const view = angle ? t(`chat.captureAngles.${angle}`, angle) : t("chat.imagePreview");
      const hasRepeatedView = (angleCounts.get(angle) || 0) > 1;
      const batchLabel = hasRepeatedView && receipts.length > 1 ? `${view} · ${heading}` : view;
      const duplicateInReceipt = hasRepeatedView && sorted.some((image) => image.uri !== uri && image.angle === angle);
      const suffix = duplicateInReceipt ? ` · ${viewIndex + 1}` : "";
      return { uri, label: batchLabel + suffix, caption: view + suffix };
    });
    return { heading, time: formatLocalMessageTime(timestamp, i18n.resolvedLanguage), images: labels };
  });
  const flatImages = groups.flatMap((group) => group.images.map((image) => ({
    ...image,
    tooltip: groups.length > 1 ? (group.time ? `${image.label} · ${group.time}` : image.label) : image.caption,
  })));
  return (
    <div data-agent-capture-images data-agent-process-content className="text-muted-foreground">
      <button
        type="button"
        className="flex min-h-7 items-center gap-1.5 rounded-sm px-1 py-1 text-chat-detail text-muted-foreground transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        aria-expanded={expanded}
        onClick={() => setExpanded(value => !value)}
      >
        <Eye className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        <span>{t("chat.viewedImages", { count: flatImages.length })}</span>
        {expanded ? <ChevronDown className="h-3.5 w-3.5 shrink-0" /> : <ChevronRight className="h-3.5 w-3.5 shrink-0" />}
      </button>
      {expanded ? (
        <div className="mt-1 flex gap-2 overflow-x-auto px-1 pb-1" data-agent-capture-receipt>
          {flatImages.map(image => (
            <div key={image.uri} data-agent-capture-image className="w-24 shrink-0" title={image.tooltip}>
              <ChatCaptureThumbnail uri={image.uri} alt={image.label} className="h-20 w-24" onOpen={setPreview} />
              <div className="mt-1 truncate text-2xs text-muted-foreground">{image.caption}</div>
            </div>
          ))}
        </div>
      ) : null}
      {preview ? <ChatImagePreview {...preview} onClose={() => setPreview(null)} /> : null}
    </div>
  );
}

/** Render the server-owned ordered projection without exposing hidden reasoning. */
export function buildDurableTimelineRows(
  events: ChatTimelineEvent[] = [],
  elapsedSeconds?: number,
  steps: AgentRuntimeResponse["steps"] = [],
  options: {
    presentation?: ReturnType<typeof buildTimelinePresentation>;
    includeAssistant?: boolean;
    live?: boolean;
    waiting?: boolean;
    legacyTools?: ReadonlySet<OrderedAgentStep>;
    renderElapsed?: boolean;
    processTitleElapsed?: number;
    processSupplement?: ReactNode;
    sharedProcess?: SharedTurnProcess;
    activeSubAgentEvents?: ReadonlyMap<string, string>;
    questionRows?: TimedDialogueRow[];
    providerLine?: string;
    activeApprovalId?: string;
    approvalRuns?: readonly AgentRuntimeRun[];
    cancelled?: boolean;
    interleavedUserMessages?: InterleavedUserMessage[];
    processOpen?: boolean;
    historyOpen?: boolean;
    onProcessOpenChange?: (expanded: boolean) => void;
    renderInterleavedUserMessage?: (message: InterleavedUserMessage) => ReactNode;
    onOpenChatById?: (chatId: string) => void;
    onOpenSubAgent?: (taskId: string) => void;
    captureText?: string;
    renderQuestionActions?: (reply: string) => ReactNode;
  } = {},
): ReactNode[] {
  const presentation = options.presentation ?? buildTimelinePresentation(events, elapsedSeconds);
  const questionRows = (options.questionRows || []).filter(message => !message.alreadyInProcess);
  const steeringRows = (options.interleavedUserMessages || []).map(message => ({
    id: message.id, timestamp: message.createdAt,
    row: options.renderInterleavedUserMessage?.(message) || (
      <div data-chat-steering-message={message.id} className="flex justify-end">
        <div className="max-w-[78%] rounded-2xl bg-primary/[0.14] px-4 py-2 text-chat-body text-foreground dark:bg-primary/20">{message.text}</div>
      </div>
    ),
  }));
  const interleavedMessages = [...steeringRows, ...questionRows]
    .sort((left, right) => parseTimelineTime(left.timestamp) - parseTimelineTime(right.timestamp));
  if (!presentation.entries.length && options.processSupplement == null && !options.legacyTools?.size) {
    const dialogueRows: ReactNode[] = interleavedMessages.map(({ id, row }) => <Fragment key={id}>{row}</Fragment>);
    if (!options.sharedProcess && Number.isFinite(options.processTitleElapsed)) {
      dialogueRows.unshift(renderTurnElapsed(options.processTitleElapsed!));
    }
    return dialogueRows;
  }
  const invocationResults = pairRuntimeInvocationResults(presentation.entries, steps);
  const publicText = [options.captureText || "", ...events.filter(event => event.kind === "assistant" && !isRuntimeAssistantEvent(event))
    .map(event => event.payload.summary || "")].join("\n");
  const seenCaptureUris = new Set<string>();
  const captureEventsById = new Map<string, ChatTimelineEvent>();
  const captureQueuesByActionId = new Map<string, ChatTimelineEvent[]>();
  const consumedCaptureEvents = new Set<ChatTimelineEvent>();
  for (const event of events) {
    if (event.kind !== "tool_result" || !event.payload.captures?.length) continue;
    captureEventsById.set(event.id, event);
    const actionId = String(event.payload.actionId || "").trim();
    if (actionId) {
      const queue = captureQueuesByActionId.get(actionId) || [];
      queue.push(event);
      captureQueuesByActionId.set(actionId, queue);
    }
  }
  const takeCaptureReceipts = (calls: Array<{ invocation: TimelineInvocation; detail: unknown }>): CaptureReceipt[] => {
    const receipts: CaptureReceipt[] = [];
    for (const { invocation } of calls) {
      const direct = captureEventsById.get(invocation.id);
      let event: ChatTimelineEvent | undefined = direct && !consumedCaptureEvents.has(direct) ? direct : undefined;
      if (!event && invocation.actionId) {
        const queue = captureQueuesByActionId.get(invocation.actionId);
        event = queue?.find(candidate => !consumedCaptureEvents.has(candidate));
      }
      if (!event) continue;
      consumedCaptureEvents.add(event);
      const images = extractCaptureImages({ captures: event.payload.captures }, seenCaptureUris, publicText);
      if (images.length) receipts.push({ images, timestamp: event.timestamp });
    }
    return receipts;
  };
  const rows: ReactNode[] = [];
  const forceOpen = Boolean(options.live || options.waiting);
  const open = options.sharedProcess?.open ?? (forceOpen || Boolean(options.processOpen));
  let hasProcessActivity = Boolean(options.legacyTools?.size);
  let nextInterleavedMessage = 0;
  let queuedCaptures: Array<{ key: string; timestamp: string; receipt: CaptureReceipt }> = [];
  const flushQueuedCaptures = (upToTimestamp?: string) => {
    if (!queuedCaptures.length) return;
    const limit = upToTimestamp !== undefined ? parseTimelineTime(upToTimestamp) : Number.POSITIVE_INFINITY;
    const ready: typeof queuedCaptures = [];
    const remaining: typeof queuedCaptures = [];
    for (const item of queuedCaptures) {
      if (parseTimelineTime(item.timestamp) <= limit) ready.push(item);
      else remaining.push(item);
    }
    if (!ready.length) return;
    queuedCaptures = remaining;
    hasProcessActivity = true;
    rows.push(<CaptureImageActivity key={ready[0].key} receipts={ready.map(item => item.receipt)} />);
  };
  const appendMessagesBefore = (timestamp: string) => {
    const eventTime = parseTimelineTime(timestamp);
    while (nextInterleavedMessage < interleavedMessages.length) {
      const message = interleavedMessages[nextInterleavedMessage];
      if (parseTimelineTime(message.timestamp) > eventTime) break;
      flushToolCalls(message.timestamp);
      flushQueuedCaptures(message.timestamp);
      rows.push(<Fragment key={message.id}>{message.row}</Fragment>);
      nextInterleavedMessage += 1;
    }
  };
  const processInvocations: TimelineInvocation[] = [];
  let pendingCalls: Array<{ invocation: TimelineInvocation; detail: unknown }> = [];
  const flushToolCalls = (upToTimestamp?: string) => {
    if (!pendingCalls.length) return;
    const calls = pendingCalls;
    pendingCalls = [];
    hasProcessActivity = true;
    if (!open) return;
    const invocations = calls.map(call => call.invocation);
    const issue = invocations.find(item => !item.recoveredBy && stepStatusTone(item.status) === "danger")
      || invocations.find(item => !item.recoveredBy && (options.live || !inFlightStatus(item.status)) && outcomeLabel(item));
    const failures = invocations.filter(item => !item.recoveredBy && ["failed", "error"].includes(item.status));
    const statusLabel = issue && failures.includes(issue) ? historicalFailureLabel(failures)
      : issue ? outcomeLabel(issue) : invocations.some(item => item.recoveredBy) ? i18n.t("agent.timeline.recovered") : "";
    const groupSummary = summarizeToolGroup(calls, i18n.t, Boolean(options.live));
    rows.push(
      <div key={`tools-${calls[0].invocation.id}`} data-agent-tool-call-group data-agent-process-content data-chat-reading-id={"group:" + calls[0].invocation.id}>
        <WorkSegmentRow
          kind="tool"
          title={issue?.commandTitle || groupSummary.title}
          summaryMeta={groupSummary.summaryMeta}
          hasMoreResults={calls.some(({ invocation }) => invocation.pagination?.hasMore)}
          statusLabel={statusLabel}
          showStatus={Boolean(statusLabel)}
          statusTone={issue ? stepStatusTone(issue.status) === "danger" ? "danger" : "warn" : "muted"}
        >
          {() => calls.map(({ invocation, detail }) => renderDirectTimelineInvocation(invocation, detail, options))}
        </WorkSegmentRow>
      </div>,
    );
    const batchReceipts = takeCaptureReceipts(calls);
    if (batchReceipts.length) {
      const limit = upToTimestamp !== undefined ? parseTimelineTime(upToTimestamp) : Number.POSITIVE_INFINITY;
      const immediate: CaptureReceipt[] = [];
      for (const receipt of batchReceipts) {
        if (parseTimelineTime(receipt.timestamp) <= limit) immediate.push(receipt);
        else queuedCaptures.push({
          key: `captures-${calls[0].invocation.id}`,
          timestamp: receipt.timestamp || "",
          receipt,
        });
      }
      if (immediate.length) {
        rows.push(<CaptureImageActivity key={`captures-${calls[0].invocation.id}`} receipts={immediate} />);
      }
    }
  };
  const includeAssistant = options.includeAssistant !== false;
  const turnElapsed = options.processTitleElapsed ?? elapsedSeconds ?? presentation.elapsedSeconds;
  const finalAssistant = [...presentation.entries].reverse().find(isFinalAssistantPresentationEntry);
  const dispatchDetails: ReactNode[] = [];
  const groupedStarts = new Set<string>();
  for (let index = 0; index < presentation.entries.length; index++) {
    const entry = presentation.entries[index];
    appendMessagesBefore(entry.startedAt);
    flushQueuedCaptures(entry.startedAt);
    if (entry.type === "subagent") {
      if (groupedStarts.has(entry.id)) continue;
      flushToolCalls(entry.startedAt);
      flushQueuedCaptures(entry.startedAt);
      const start = entry.event;
      if (start.payload.status === "started" && start.payload.dispatchBatchId && subAgentTimelineTaskId(start) && options.onOpenSubAgent) {
        const starts = [start];
        const nextUser = interleavedMessages[nextInterleavedMessage];
        for (let nextIndex = index + 1; nextIndex < presentation.entries.length; nextIndex++) {
          const next = presentation.entries[nextIndex];
          // A receipt can arrive between parallel starts. Keep its own place in the process.
          if (next.type === "subagent_dispatch" && stepStatusTone(next.invocation.status) === "ok") continue;
          if (next.type !== "subagent" || next.event.payload.status !== "started" || !subAgentTimelineTaskId(next.event)
            || next.event.payload.dispatchBatchId !== start.payload.dispatchBatchId
            || next.event.turnId !== start.turnId || next.event.clientTurnId !== start.clientTurnId || next.event.sessionId !== start.sessionId
            || (nextUser && parseTimelineTime(nextUser.timestamp) <= parseTimelineTime(next.startedAt))) break;
          starts.push(next.event);
        }
        if (starts.length > 1) {
          rows.push(<SubAgentStartRow key={entry.id} events={starts} onOpen={options.onOpenSubAgent} />);
          for (const member of starts) groupedStarts.add(member.id);
          continue;
        }
      }
      rows.push(<SubAgentTimelineRow key={entry.id} event={entry.event} activeStatus={options.activeSubAgentEvents?.get(entry.event.id)} onOpenSubAgent={options.onOpenSubAgent} />);
      continue;
    }
    if (entry.type === "subagent_dispatch") {
      flushToolCalls(entry.startedAt);
      flushQueuedCaptures(entry.startedAt);
      hasProcessActivity ||= stepStatusTone(entry.invocation.status) !== "danger";
      processInvocations.push(entry.invocation);
      const receipt = <SubAgentReceipt key={entry.id} invocation={entry.invocation} detail={invocationResults.get(entry.id)} live={options.live} />;
      if (stepStatusTone(entry.invocation.status) === "ok" && presentation.entries.some(item => item.type === "subagent")) {
        dispatchDetails.push(receipt);
      } else if (open || stepStatusTone(entry.invocation.status) === "danger") {
        rows.push(receipt);
      }
      continue;
    }
    if (entry.type === "context_compaction") {
      flushToolCalls(entry.startedAt);
      flushQueuedCaptures(entry.startedAt);
      rows.push(
        <div key={entry.id} data-agent-context-compaction className="flex items-center gap-1.5 px-1 text-xs text-muted-foreground">
          <Check className="h-3.5 w-3.5" aria-hidden="true" />
          <span>{i18n.t("compact.autoCompleted")}</span>
        </div>,
      );
      continue;
    }
    if (entry.type === "assistant") {
      flushToolCalls(entry.startedAt);
      flushQueuedCaptures(entry.startedAt);
      if (!includeAssistant) continue;
      if (entry.phase === "final_answer" || entry.id === finalAssistant?.id) {
        if (entry.id === finalAssistant?.id && options.processSupplement != null && options.historyOpen) {
          rows.push(<Fragment key="agent-process-supplement">{options.processSupplement}</Fragment>);
        }
        rows.push(renderFinalAssistantRow(entry, options.renderQuestionActions?.(entry.text)));
      } else {
        rows.push(
          <div key={entry.id} data-chat-reading-id={entry.id} className="space-y-1 px-1 text-chat-body" data-chat-quote-content>
            <ChatMarkdown text={entry.text} />
            {options.renderQuestionActions?.(entry.text)}
          </div>,
        );
      }
      continue;
    }
    for (const storedInvocation of entry.invocations) {
      appendMessagesBefore(storedInvocation.startedAt);
      // Stop ends the client observation, not the tool's side effects. Without
      // a result we can say interrupted, never success or still running.
      const invocation = options.cancelled
        && inFlightStatus(storedInvocation.status.toLowerCase())
        ? { ...storedInvocation, status: "interrupted" }
        : storedInvocation;
      processInvocations.push(invocation);
      const detail = invocationResults.get(invocation.id);
      const unresolved = !invocation.recoveredBy && ["partial", "unknown", "rollback_failed", "blocked"].includes(invocation.status);
      if (invocation.kind === "process" || unresolved
        || (["needs_user_action", "awaiting_approval"].includes(invocation.status) && pendingApprovalFromReceipt(detail))) {
        flushToolCalls(storedInvocation.startedAt);
        flushQueuedCaptures(storedInvocation.startedAt);
        rows.push(renderDirectTimelineInvocation(invocation, detail, options));
      } else {
        pendingCalls.push({ invocation, detail });
      }
    }
  }
  flushToolCalls();
  flushQueuedCaptures();
  while (nextInterleavedMessage < interleavedMessages.length) {
    const message = interleavedMessages[nextInterleavedMessage];
    rows.push(<Fragment key={message.id}>{message.row}</Fragment>);
    nextInterleavedMessage += 1;
  }
  if (open && dispatchDetails.length) rows.push(<details key="dispatch" className="px-1 text-xs text-muted-foreground">
    <summary className="cursor-pointer">{i18n.t("agent.timeline.details")}</summary>{dispatchDetails}
  </details>);
  if (options.processSupplement != null) {
    if (!options.historyOpen) {
      rows.unshift(<Fragment key="agent-process-supplement">{options.processSupplement}</Fragment>);
    } else if (!finalAssistant) {
      rows.push(<Fragment key="agent-process-supplement">{options.processSupplement}</Fragment>);
    }
  }
  const captureRows = open || !hasProcessActivity ? buildCaptureImageRows(steps, publicText, events, seenCaptureUris) : [];
  hasProcessActivity ||= captureRows.length > 0;
  const failureText = historicalFailureLabel(options.legacyTools?.size
    ? Array.from(options.legacyTools, ({ step }) => step) : processInvocations);
  const hasCommentary = presentation.entries.some(entry => entry.type === "assistant" && entry.phase === "commentary");
  if (!options.sharedProcess && (hasProcessActivity || (options.renderElapsed && (hasCommentary || Number.isFinite(turnElapsed))))) {
    rows.unshift(hasProcessActivity ? (
      <WorkSegmentRow key="turn-elapsed" kind="process" processHeader
        title={turnProcessDisplayTitle(turnElapsed, i18n.t)}
        statusLabel={failureText} showStatus={Boolean(failureText)} statusTone="muted"
        controlledOpen={open} onOpenChange={options.onProcessOpenChange} forceOpen={forceOpen} />
    ) : renderTurnElapsed(turnElapsed));
  }
  if (options.providerLine && finalAssistant) {
    rows.push(<div key="agent-turn-provider" className="mt-2 px-1 text-2xs leading-relaxed text-muted-foreground">{options.providerLine}</div>);
  }
  if (open) rows.push(...captureRows);
  return rows;
}

function SubAgentTimelineRow({ event, activeStatus, onOpenSubAgent }: {
  event: ChatTimelineEvent;
  activeStatus?: string;
  onOpenSubAgent?: (taskId: string) => void;
}) {
  const taskId = subAgentTimelineTaskId(event);
  const status = event.payload.status || event.payload.subagentStatus || "";
  const displayStatus = activeStatus ?? status;
  const label = event.payload.label || i18n.t("agent.subagentTask");
  const role = event.payload.subagentRole || event.payload.tool || "";
  const roleLabel = role ? subAgentRoleLabel(role) : "";
  const routeLabel = formatSubAgentRouteLabel(
    event.payload.subagentProvider,
    event.payload.subagentModel,
    event.payload.subagentThinkingLevel,
  );
  const tone = subAgentStatusTone(displayStatus);
  const toneClass = tone === "ok"
    ? "text-success"
    : tone === "warn"
      ? "text-warning"
      : tone === "danger"
        ? "text-destructive"
        : "text-muted-foreground";
  const content = <>
    <Bot className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
    {roleLabel ? (
      <Badge tone="muted" className="h-5 shrink-0 px-1.5 text-2xs font-normal" data-subagent-role={role}>
        {roleLabel}
      </Badge>
    ) : null}
    <span className="min-w-0 truncate text-chat-detail text-foreground/90">{label}</span>
    <span className={cn("shrink-0 text-xs font-medium", toneClass)}>{displaySubAgentStatus(displayStatus)}</span>
    {["failed", "paused", "completed"].includes(status) && event.payload.summary && (
      <span className="max-w-full truncate text-xs" data-app-tooltip={event.payload.summary}>{event.payload.summary.split("\n", 1)[0]}</span>
    )}
    {routeLabel ? (
      <span className="min-w-0 truncate text-2xs text-muted-foreground" data-subagent-assigned-model>
        {routeLabel}
      </span>
    ) : null}
  </>;
  return <div data-subagent-activity={taskId || event.id} data-subagent-status={status}>
    {taskId && onOpenSubAgent ? (
      <button type="button" onClick={() => onOpenSubAgent(taskId)}
        className="flex min-h-7 w-fit max-w-full flex-wrap items-center gap-x-2 gap-y-1 rounded-md px-1 text-left text-muted-foreground hover:bg-muted/70 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
        {content}
      </button>
    ) : <div className="flex min-h-7 w-fit max-w-full flex-wrap items-center gap-x-2 gap-y-1 px-1 text-muted-foreground">{content}</div>}
  </div>;
}

function inFlightStatus(status: string): boolean {
  return ["waiting", "pending", "running", "started", "prepared", "retrying"].includes(status);
}

function SubAgentReceipt({ invocation, detail, live }: { invocation: TimelineInvocation; detail: unknown; live?: boolean }) {
  const { t } = useTranslation();
  const status = invocation.status.toLowerCase();
  const resume = invocation.label === "vrcforge_resume_subagent";
  const wait = invocation.label === "vrcforge_wait_for_subagent";
  const failed = ["failed", "error", "denied", "rejected", "partial", "unknown", "rollback_failed"].includes(status);
  const inFlight = inFlightStatus(status);
  const cannotResume = resume && invocation.summary === "this sub-agent role does not support history resume.";
  const title = wait ? t("chat.childWait") : failed ? t(resume ? "chat.childResumeFailed" : "chat.childStartFailed")
    : t(resume ? "chat.childResume" : "chat.childDelegate");
  const statusLabel = failed || status === "not_executed" ? outcomeLabel(invocation)
    : inFlight ? (live ? t("chat.runtimeTerminal.operationAwaitingResult") : "")
    : stepStatusTone(status) === "ok" ? "" : invocation.status;
  return <RunRow readingId={invocation.id} icon="subagent" title={title} statusTone={inFlight && !live ? "muted" : stepStatusTone(status)} statusLabel={statusLabel} detailCard>
    {failed && !wait && <p>{t(cannotResume ? "chat.childCannotResume" : "chat.childDispatchHelp")}</p>}
    {invocation.detailRef ? <LoadedInvocationOutput invocation={invocation} locator={invocation.detailRef} />
      : <ToolInvocationOutput invocation={invocation} detail={detail}
          failureBody={invocation.summary && !cannotResume ? <p>{invocation.summary}</p> : null} />}
  </RunRow>;
}

function renderFinalAssistantRow(entry: Extract<TimelinePresentationEntry, { type: "assistant" }>, questionActions?: ReactNode): ReactNode {
  return questionActions ? renderPlanReplyRow(entry.text, "", questionActions, entry.id) : (
    <div key={entry.id} data-chat-reading-id={entry.id} className="space-y-1 px-1 pt-0.5 text-chat-body text-foreground" data-chat-quote-content data-vrcforge-final-reply>
      <ChatMarkdown text={entry.text} />
    </div>
  );
}

function renderRuntimeTerminalStatus(notice: RuntimeTerminalNotice, t: typeof i18n.t): ReactNode {
  if (notice.code === "question_pending" && notice.userActionSummary) {
    return <section key="runtime-waiting-user" role="status" data-chat-user-action-awaiting-receipt
      className="my-1 rounded-xl border border-primary/35 bg-background p-3" aria-label={t("questionCard.waitingForAction")}>
      <div className="mb-3 flex items-center gap-2 px-2 text-sm font-semibold">
        <Hand className="h-4 w-4 text-primary" aria-hidden="true" />
        {t("questionCard.waitingForAction")}
      </div>
      <UserActionSummaryDetails summary={notice.userActionSummary} />
    </section>;
  }
  return (
    <div
      key={notice.hardError ? "runtime-hard-error" : "runtime-terminal-status"}
      data-vrcforge-terminal-status={notice.code}
      data-vrcforge-hard-error={notice.hardError || undefined}
      role={notice.hardError ? "alert" : "status"}
      className={cn("space-y-1.5 px-1 py-1 text-sm leading-relaxed", notice.hardError ? "text-destructive" : "text-muted-foreground")}
    >
      {notice.label ? <div className="flex items-center gap-1.5 text-xs font-medium">
        <AlertTriangle className="h-3.5 w-3.5" aria-hidden="true" />
        <span>{notice.label}</span>
      </div> : null}
      <p className="whitespace-pre-wrap break-words select-text">{notice.text}</p>
      <ToolDiagnostics value={notice.diagnostics} />
    </div>
  );
}

function parseTimelineTime(value?: string): number {
  const timestamp = value ? Date.parse(value) : Number.NaN;
  return Number.isFinite(timestamp) ? timestamp : Number.POSITIVE_INFINITY;
}


function renderDirectTimelineInvocation(
  invocation: TimelineInvocation,
  detail: unknown,
  { activeApprovalId, approvalRuns, onOpenChatById, live }: {
    activeApprovalId?: string;
    approvalRuns?: readonly AgentRuntimeRun[];
    onOpenChatById?: (chatId: string) => void;
    live?: boolean;
  },
): ReactNode {
  if (invocation.attempts) {
    return <RunRow key={invocation.id} readingId={invocation.id} icon="plan" title={i18n.t("agent.timeline.modelRetry")}
      statusTone={invocation.status === "recovered" ? "ok" : invocation.status === "failed" ? "danger" : "warn"}
      statusLabel={invocation.status === "recovered" ? i18n.t("agent.timeline.recovered")
        : invocation.status === "failed" ? i18n.t("agent.timeline.retryFailed")
        : invocation.status === "retrying" ? i18n.t("agent.timeline.retrying") : i18n.t("subagent.statusInterrupted")}>
      {invocation.attempts.map((attempt, index) => <p key={index}>{attempt}</p>)}
    </RunRow>;
  }
  if (invocation.kind === "process") {
    const commentary = invocation.summary || invocation.label;
    return (
      <div
        key={invocation.id}
        data-agent-timeline-invocation="process" data-chat-reading-id={invocation.id}
        className="px-1 text-chat-body text-muted-foreground"
      >
        <ChatMarkdown text={commentary} />
      </div>
    );
  }
  const pendingApproval = ["needs_user_action", "awaiting_approval"].includes(invocation.status) ? pendingApprovalFromReceipt(detail) : undefined;
  if (pendingApproval) {
    return <TimelineApprovalReceipt key={invocation.id} invocation={invocation} detail={detail}
      pendingApproval={pendingApproval} activeApprovalId={activeApprovalId} approvalRuns={approvalRuns} onOpenChatById={onOpenChatById} />;
  }
  const status = invocation.status.toLowerCase();
  const danger = ["failed", "error", "denied", "not_executed", "partial", "unknown", "rollback_failed"].includes(status);
  const halted = ["interrupted", "cancelled", "canceled", "rejected", "rolled_back"].includes(status);
  const inFlight = inFlightStatus(status);
  const shownStatus = inFlight && !live ? "" : outcomeLabel(invocation);
  return (
    <RunRow
      key={invocation.id}
      readingId={invocation.id}
      icon={workBatchIcon(invocation.kind)}
      title={[invocationOperationTitle(invocation, i18n.t, false, Boolean(live)), invocation.targetLabel || invocationTarget(detail)].filter(Boolean).join(" · ")}
      statusTone={invocation.recoveredBy ? "ok" : danger ? "danger" : halted ? "muted" : inFlight ? (live ? "warn" : "muted") : status === "awaiting_approval" ? "warn" : "ok"}
      statusLabel={shownStatus || invocation.status}
      showCompactStatus={Boolean(shownStatus)}
      pagination={invocation.pagination}
      detailCard
    >
      {invocation.detailRef ? <LoadedInvocationOutput invocation={invocation} locator={invocation.detailRef} onOpenChatById={onOpenChatById} />
        : <ToolInvocationOutput invocation={invocation} detail={detail} onOpenChatById={onOpenChatById} />}
    </RunRow>
  );
}

export function approvalReceiptStatus(runs: readonly AgentRuntimeRun[] | undefined, approvalId: string) {
  const matchingRuns = runs?.filter(run => run.approvalId === approvalId);
  const applied = matchingRuns?.find(run => run.event === "approval_applied");
  const failed = matchingRuns?.some(run => run.event === "approval_failed");
  const rejected = matchingRuns?.some(run => run.status === "denied" || run.status === "rejected");
  const approved = matchingRuns?.some(run => run.event === "approval_approved");
  return failed ? "skillStatus.failed"
    : rejected ? "agent.rejected"
    : (applied?.completionStatus === "ok" || applied?.completionStatus === "done") ? "approval.receiptApplied"
    : approved ? "approval.receiptApproved"
    : undefined;
}

function TimelineApprovalReceipt({invocation, detail, pendingApproval, activeApprovalId, approvalRuns, onOpenChatById}: {
  invocation: TimelineInvocation; detail: unknown; pendingApproval: AgentApproval; activeApprovalId?: string;
  approvalRuns?: readonly AgentRuntimeRun[]; onOpenChatById?: (id: string) => void;
}) {
  const contextRuns = useContext(TimelineApprovalRuns);
  const presentation = presentApproval(pendingApproval, i18n.t);
  const decision = approvalReceiptStatus(approvalRuns ?? contextRuns, pendingApproval.id);
  const pending = !decision && activeApprovalId === pendingApproval.id;
  const statusKey = decision || (pending ? "approval.needsApproval" : "approval.requestTitle");
  return (
    <RunRow
      readingId={invocation.id}
      icon={workBatchIcon(invocation.kind)}
      title={presentation.title}
      statusTone={decision === "skillStatus.failed" ? "danger" : statusKey === "approval.receiptApplied" ? "ok" : pending ? "warn" : "muted"}
      statusLabel={i18n.t(statusKey)}
      showCompactStatus
      detailCard
    >
      <div className="space-y-1 px-2 py-1.5" data-agent-approval-receipt={pendingApproval.id}>
        <p className="text-muted-foreground">{pending ? presentation.summary : invocationOperationTitle(invocation, i18n.t)}</p>
        {invocation.detailRef ? <LoadedInvocationOutput invocation={invocation} locator={invocation.detailRef} onOpenChatById={onOpenChatById} />
          : <ToolDiagnostics value={detail} />}
      </div>
    </RunRow>
  );
}

// Use the persisted result's explicit path, never its prose or file contents,
// to identify the object. The full path remains in the expandable detail.
function invocationTarget(detail: unknown): string {
  if (!detail || typeof detail !== "object" || !("path" in detail)) return "";
  const path = (detail as { path?: unknown }).path;
  return typeof path === "string" ? path.trim().replace(/\\/g, "/").split("/").filter(Boolean).pop() || "" : "";
}

function summarizeToolGroup(
  calls: Array<{ invocation: TimelineInvocation; detail: unknown }>,
  t: typeof i18n.t,
  live: boolean,
): { title: string; summaryMeta?: string } {
  const verbs = [...new Set(calls.map(({ invocation }) => invocationOperationTitle(invocation, t, true, live)))];
  const genericVerb = t("agent.callTool");
  if (calls.length === 1) {
    const label = calls[0].invocation.label;
    const hideTarget = isToolDirectoryInvocation(label) || label === "vrcforge_tool_registry";
    const target = hideTarget ? "" : calls[0].invocation.targetLabel || invocationTarget(calls[0].detail);
    return { title: target ? `${verbs[0]} · ${target}` : verbs[0] };
  }
  const specificVerbs = verbs.filter((verb) => verb !== genericVerb);
  if (!specificVerbs.length) {
    return { title: t("agent.timeline.callTools", { count: calls.length }) };
  }
  return {
    title: specificVerbs.slice(0, 2).join(" · "),
    summaryMeta: t("agent.timeline.callTools", { count: calls.length }),
  };
}

function invocationOperationTitle(invocation: TimelineInvocation, t: typeof i18n.t, compact = false, live = true): string {
  if (invocation.commandTitle) return invocation.commandTitle;
  if (invocation.label === OUTFIT_INSPECTION_TOOL) return t("subagent.inspection.scanActivity");
  const operationKey = toolOperationDisplayKey(invocation.label, compact ? invocation.kind : undefined);
  const tool = operationKey ? t(operationKey) : timelineInvocationDisplayLabel(invocation.label);
  const normalizedStatus = invocation.status.toLowerCase();
  if (!compact && live && normalizedStatus === "prepared") return t("agent.timeline.preparedTool", { tool });
  if (!compact && ["failed", "error"].some((value) => normalizedStatus.includes(value))) {
    return invocation.kind === "tool" && ["failed", "error"].includes(normalizedStatus)
      ? tool
      : t("agent.timeline.failedTool", { tool });
  }
  if (!compact && live && ["started", "running", "pending"].includes(normalizedStatus)) {
    return t("agent.timeline.runningTool", { tool });
  }
  if (operationKey) return tool;
  return compact ? t("agent.callTool") : t("agent.timeline.callTool", { tool });
}

function historicalFailureLabel(invocations: Array<{ status?: string }>): string {
  const count = invocations.filter((invocation) => stepStatusTone(invocation.status || "") === "danger").length;
  return count ? i18n.t("agent.timeline.failureRecords", { count }) : "";
}

function turnProcessDisplayTitle(
  elapsedSeconds: number | undefined,
  t: typeof i18n.t,
): string {
  if (!Number.isFinite(elapsedSeconds)) return t("agent.timeline.worked");
  const seconds = Math.max(0, Math.round(elapsedSeconds!));
  const minutes = Math.floor(seconds / 60);
  const hours = Math.floor(minutes / 60);
  const duration = hours > 0 ? t("format.hoursMinutes", { h: hours, m: minutes % 60 })
    : minutes > 0 ? t("format.minutesSeconds", { m: minutes, s: seconds % 60 }) : t("format.seconds", { n: seconds });
  return t("agent.turnDuration", { duration });
}

function renderTurnElapsed(elapsedSeconds: number | undefined) {
  return (
    <div key="turn-elapsed" className="flex items-center gap-x-2 px-1 text-chat-detail text-muted-foreground tabular-nums">
      <span data-chat-turn-elapsed data-agent-turn-process-title>{turnProcessDisplayTitle(elapsedSeconds, i18n.t)}</span>
    </div>
  );
}

export function SharedTurnProcessHeader({ process }: { process: SharedTurnProcess }) {
  const paused = process.waitingForUser || process.waitingForApproval;
  const start = process.liveStartedAt;
  const clock = useRef({ start, excluded: 0, pausedAt: 0 });
  const [elapsed, setElapsed] = useState(0);
  useEffect(() => {
    if (!start) return;
    if (clock.current.start !== start) clock.current = { start, excluded: 0, pausedAt: 0 };
    const current = clock.current;
    if (paused) current.pausedAt = Date.now();
    else if (current.pausedAt) {
      current.excluded += Date.now() - current.pausedAt;
      current.pausedAt = 0;
    }
    const update = () => setElapsed(Math.max(0, (Date.now() - start - current.excluded) / 1000));
    update();
    if (paused) return;
    const timer = window.setInterval(update, 1000);
    return () => window.clearInterval(timer);
  }, [start, paused]);
  const seconds = start ? (process.elapsedSeconds ?? 0) + elapsed : process.elapsedSeconds;
  return <WorkSegmentRow kind="process" processHeader title={turnProcessDisplayTitle(seconds, i18n.t)}
    statusLabel={i18n.t("agent.timeline.failureRecords", { count: process.failures })} showStatus={process.failures > 0}
    statusTone="muted" controlledOpen={process.open} onOpenChange={process.onOpenChange}
    forceOpen={process.live || process.waiting || process.waitingForUser || process.waitingForApproval} />;
}

export function SharedTurnContinuationAnchor({ segmentIndex }: { segmentIndex: number }) {
  const { t } = useTranslation();
  return (
    <div
      className="flex items-center gap-1.5 px-1 text-2xs text-muted-foreground"
      data-chat-process-segment-anchor={segmentIndex}
    >
      <span className="h-1.5 w-1.5 rounded-full bg-border" aria-hidden="true" />
      <span>{t("chat.processContinued", { defaultValue: "Continued" })}</span>
    </div>
  );
}

function renderTurnProvider(providerLine: string): ReactNode {
  return (
    <div
      key="agent-turn-metadata"
      data-agent-turn-metadata
      className="mt-3 flex flex-wrap items-center gap-x-2 gap-y-1 border-t border-border/60 px-1 pt-2 text-2xs leading-relaxed text-muted-foreground"
    >
      <span className="text-muted-foreground">{providerLine}</span>
    </div>
  );
}

function workBatchIcon(kind: TimelineBatchKind): "shell" | "skill" | "plan" {
  if (kind === "command") return "shell";
  if (kind === "tool" || kind === "file_edit" || kind === "subagent") return "skill";
  return "plan";
}

function buildAgentTimelineRowsFromSteps({
  steps,
  response,
  shell,
  vision,
  skill,
  write,
  approval,
  approvalAction,
  onModifyApproval,
  providerLine,
  planLabel,
  awaitingApproval,
  elapsedSeconds,
  renderQuestionActions,
  t,
}: {
  steps: OrderedAgentStep[];
  response: AgentRuntimeResponse;
  shell?: AgentRuntimeResponse["shell"];
  vision?: AgentRuntimeResponse["vision"];
  skill?: AgentSkillResult;
  write?: AgentRuntimeResponse["write"];
  approval?: AgentApproval | null;
  approvalAction?: ApprovalActionState;
  onModifyApproval?: (approval: AgentApproval, revisionReason?: string, denyReasonCode?: string) => void;
  providerLine: string;
  planLabel: string;
  awaitingApproval: boolean;
  elapsedSeconds?: number;
  renderQuestionActions?: (reply: string) => ReactNode;
  t: typeof i18n.t;
}): ReactNode[] {
  const rows: ReactNode[] = [];
  const countSteps = (kind: string) => steps.filter(({ normalizedKind }) => normalizedKind === kind).length;
  const visionStepCount = countSteps("vision");
  const shellStepCount = countSteps("shell");
  const skillStepCount = countSteps("skill");
  const writeStepCount = countSteps("write");
  for (const entry of steps) {
    const { step, sourceIndex, normalizedKind } = entry;
    const rowKey = `${normalizedKind}-${sourceIndex}`;
    const invocation = stepInvocation(entry);
    if (invocation) {
      rows.push(renderDirectTimelineInvocation(invocation, step.result, {}));
      continue;
    }
    if (normalizedKind === "assistant") {
      const answer = step.authorRole !== "runtime" && step.summary;
      if (answer) {
        rows.push(renderPlanReplyRow(answer, planLabel, renderQuestionActions?.(answer), rowKey));
      }
      continue;
    }
    if (normalizedKind === "plan") continue;
    if (normalizedKind === "reasoning") {
      rows.push(
      );
      continue;
    }
    if (normalizedKind === "vision") {
      const detailedVision = visionStepCount === 1 ? vision : undefined;
      const stepVisionStatus = step.status || detailedVision?.status || "vision";
      const stepVisionProvider = step.provider || detailedVision?.provider;
      const stepVisionModel = step.model || detailedVision?.model;
      rows.push(
        <RunRow
          key={rowKey}
          icon="vision"
          title={stepVisionStatus === "analyzed"
              ? t("vision.stepTitle", {
                  model: chatModelName(stepVisionModel, stepVisionProvider) || "vision",
                })
              : step.tool || t("vision.stepTitleSkipped")}
          statusTone={stepVisionStatus === "analyzed" ? "ok" : stepVisionStatus === "error" || stepVisionStatus === "failed" ? "danger" : "warn"}
          statusLabel={stepVisionStatus === "analyzed"
              ? t("vision.images", { count: step.imageCount ?? detailedVision?.imageCount ?? 0 })
              : stepVisionStatus === "error" || stepVisionStatus === "failed"
                ? t("skillStatus.failed")
                : stepVisionStatus}
        >
          {detailedVision?.imageNames && detailedVision.imageNames.length > 0 ? (
            <DataLine label={t("vision.images")} value={detailedVision.imageNames.join(", ")} />
          ) : null}
          {(step.source || detailedVision?.source) ? <DataLine label={t("vision.source")} value={(step.source || detailedVision?.source) === "main" ? t("vision.sourceMain") : t("vision.sourceProfile")} /> : null}
          {stepVisionStatus === "analyzed" && (step.usage?.totalTokens || detailedVision?.usage?.totalTokens) ? (
            <DataLine label={t("vision.tokens")} value={String(step.usage?.totalTokens || detailedVision?.usage?.totalTokens)} />
          ) : null}
          {detailedVision?.text ? <OutputBlock label={t("vision.analysis")} value={detailedVision.text} /> : null}
          {detailedVision?.error ? <ToolFailure kind="vision" summary={step.summary} diagnostic={[detailedVision.error, detailedVision.reason, step.summary].filter(Boolean).join("\n")} /> : null}
          {detailedVision?.reason && !detailedVision.error && stepVisionStatus !== "analyzed" ? <DataLine label={t("vision.reason")} value={detailedVision.reason} /> : null}
          {step.summary && !detailedVision?.error && <OutputBlock label={t("agent.stepSummary")} value={step.summary} />}
        </RunRow>,
      );
      continue;
    }
    if (normalizedKind === "shell") {
      const detailedShell = shellStepCount === 1 ? shell : undefined;
      const stepShellStatus = step.status || detailedShell?.status || "shell";
      const stepResult = step.result !== undefined ? step.result : detailedShell?.result;
      const stepShellResult = asAgentShellResult(stepResult);
      rows.push(
        <RunRow
          key={rowKey}
          icon="shell"
          title={step.tool || detailedShell?.classification?.command || "shell"}
          statusTone={stepShellResult ? (stepShellResult.ok ? "ok" : "danger") : stepStatusTone(stepShellStatus)}
          statusLabel={stepShellResult
              ? t("shell.exitCodeDuration", { code: stepShellResult.exitCode, time: formatDuration(stepShellResult.durationSeconds) })
              : awaitingApproval
                ? t("shell.awaitConfirmation")
                : stepShellStatus}
        >
          {detailedShell?.classification ? <DataLine label={t("approval.directory")} value={detailedShell.classification.cwd} /> : null}
          {detailedShell?.classification ? <div className="overflow-hidden rounded-md border border-border bg-muted/50 p-3 font-mono text-xs">
            <pre className="whitespace-pre-wrap break-words">{detailedShell.classification.command}</pre>
          </div> : null}
          {detailedShell?.classification?.reasons.length ? (
            <div className="flex flex-wrap gap-2">
              {detailedShell.classification.reasons.map((reason) => (
                <Badge key={reason} tone="muted" className="max-w-full">
                  <span className="truncate">{reason}</span>
                </Badge>
              ))}
            </div>
          ) : null}
          {stepShellResult ? (
            <>
              <DataLine label={t("shell.elapsed")} value={formatDuration(stepShellResult.durationSeconds)} />
              <OutputBlock label={t("shell.output")} value={stepShellResult.stdout} />
              {stepShellResult.stdoutTruncated || stepShellResult.stderrTruncated ? <span>{t("agent.timeline.toolResultTruncated")}</span> : null}
              {stepShellResult.stderr ? <OutputBlock label={t("shell.errorOutput")} value={stepShellResult.stderr} danger /> : null}
            </>
          ) : stepResult !== undefined ? <PayloadOutputBlock label={t("skills.data")} value={stepResult} /> : null}
          {step.error || detailedShell?.error ? <ToolFailure kind="shell" summary={step.summary} diagnostic={[(step.error || detailedShell?.error), step.summary].filter(Boolean).join("\n")} /> : null}
          {step.summary && !step.error && !detailedShell?.error ? <DataLine label={t("agent.stepSummary")} value={step.summary} /> : null}
        </RunRow>,
      );
      continue;
    }
    if (normalizedKind === "skill") {
      const detailedSkill = skillStepCount === 1 ? skill : undefined;
      const stepSkillTool = step.tool || skill?.tool || t("skills.skillCall");
      const stepSkillStatus = step.status || skill?.status || "skill";
      const stepResult = step.result !== undefined ? step.result : detailedSkill?.result;
      rows.push(
        <RunRow key={rowKey} icon="skill" title={stepSkillTool} statusTone={detailedSkill ? skillTone(detailedSkill) : stepStatusTone(stepSkillStatus)} statusLabel={displaySkillStatus(stepSkillStatus)}>
          <DataLine label={t("skills.tool")} value={stepSkillTool} mono />
          <ToolInput value={step.arguments ?? step.input ?? step.params ?? step.paramsSummary ?? detailedSkill?.paramsSummary} />
          {detailedSkill?.category ? <DataLine label={t("skills.category")} value={detailedSkill.category} /> : null}
          {step.error || detailedSkill?.error ? <ToolFailure kind="skill" summary={step.summary} diagnostic={[(step.error || detailedSkill?.error), step.summary].filter(Boolean).join("\n")} /> : null}
          {stepResult !== undefined ? <PayloadOutputBlock label={t("skills.data")} value={stepResult} /> : null}
          {step.summary && !step.error && !detailedSkill?.error ? <DataLine label={t("agent.stepSummary")} value={step.summary} /> : null}
        </RunRow>,
      );
      continue;
    }
    if (normalizedKind === "write") {
      const detailedWrite = writeStepCount === 1 ? write : undefined;
      const stepWriteTool = step.tool || write?.tool || t("skills.skillCall");
      const status = step.status || write?.status || "pending";
      const stepResult = step.result !== undefined ? step.result : detailedWrite?.result;
      rows.push(
        <RunRow key={rowKey} icon="plan" title={stepWriteTool} statusTone={stepStatusTone(status)} statusLabel={status}>
          <DataLine label="Tool" value={stepWriteTool} mono />
          {detailedWrite?.approvalId ? <DataLine label="Approval" value={detailedWrite.approvalId} mono /> : null}
          {detailedWrite?.paramsSummary ? <PayloadDataLine label={t("skills.data")} value={detailedWrite.paramsSummary} /> : null}
          {stepResult !== undefined ? <PayloadOutputBlock label={t("skills.data")} value={stepResult} /> : null}
          {step.error || detailedWrite?.error ? <ToolFailure kind="write" summary={step.summary} diagnostic={[(step.error || detailedWrite?.error), step.summary].filter(Boolean).join("\n")} /> : null}
          {step.summary && !step.error && !detailedWrite?.error ? <DataLine label={t("agent.stepSummary")} value={step.summary} /> : null}
        </RunRow>,
      );
      continue;
    }
    if (normalizedKind === "approval") {
      if (approval && approvalAction !== "approve" && approvalAction !== "reject") {
        rows.push(
          <div key={rowKey}>
            <InlineApprovalCard approval={approval} action={approvalAction} onModify={onModifyApproval} />
          </div>,
        );
      } else if (awaitingApproval) {
        rows.push(
          <div key={rowKey} className="flex items-center gap-2 px-1 py-1 text-xs text-warning">
            <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
            <span>{t("approval.awaitingInline")}</span>
          </div>,
        );
      }
      continue;
    }
    if (normalizedKind === "result" && (step.result !== undefined || response.result !== undefined)) {
      const result = (step.result !== undefined ? step.result : response.result) as { ok?: boolean; status?: string; message?: string } | AgentShellResult;
      rows.push(
        <RunRow
          key={rowKey}
          icon="shell"
          title={typeof result === "string" ? "result" : "result"}
          statusTone={
            (result as AgentShellResult)?.ok === false
            || stepStatusTone(String((result as { status?: string } | null)?.status ?? "")) === "danger"
            || stepStatusTone(response.write?.status ?? "") === "danger"
              ? "danger"
              : "muted"
          }
          statusLabel={(typeof result === "object" && result && "status" in result && typeof (result as { status?: string }).status === "string")
            ? String((result as { status?: string }).status)
            : "result"}
        >
          <PayloadOutputBlock label={t("agent.stepSummary")} value={result} />
          {step.summary ? <DataLine label={t("agent.stepSummary")} value={step.summary} /> : null}
        </RunRow>,
      );
      continue;
    }
    if (normalizedKind === "shellError" && shell?.error) {
      rows.push(
        <RunRow key={rowKey} icon="shell" title={t("shell.executionError")} statusTone="danger" statusLabel={t("skillStatus.failed")}>
          <ToolFailure kind="shell" diagnostic={shell.error} />
        </RunRow>,
      );
      continue;
    }
    if (step.summary) {
      rows.push(
        <RunRow key={rowKey} icon="plan" title={step.kind || "step"} statusTone="muted" statusLabel={step.status || "step"}>
          <DataLine label={t("agent.stepSummary")} value={step.summary} />
        </RunRow>,
      );
    }
  }
  if (shell?.error && !steps.some(({ step }) => isStepKindError(step.kind))) {
    rows.push(
      <RunRow key="shell-error-fallback" icon="shell" title={t("shell.executionError")} statusTone="danger" statusLabel={t("skillStatus.failed")}>
        <ToolFailure kind="shell" diagnostic={shell.error} />
      </RunRow>,
    );
  }
  return rows;
}

function buildLegacyAgentTimelineRows({
  response,
  shell,
  vision,
  skill,
  write,
  approval,
  approvalAction,
  onModifyApproval,
  planLabel,
  providerLine,
  awaitingApproval,
  elapsedSeconds,
  renderQuestionActions,
  t,
}: {
  response: AgentRuntimeResponse;
  shell?: AgentRuntimeResponse["shell"];
  vision?: AgentRuntimeResponse["vision"];
  skill?: AgentSkillResult;
  write?: AgentRuntimeResponse["write"];
  approval?: AgentApproval | null;
  approvalAction?: ApprovalActionState;
  onModifyApproval?: (approval: AgentApproval, revisionReason?: string, denyReasonCode?: string) => void;
  planLabel: string;
  providerLine: string;
  awaitingApproval: boolean;
  elapsedSeconds?: number;
  renderQuestionActions?: (reply: string) => ReactNode;
  t: typeof i18n.t;
}): ReactNode[] {
  const rows: ReactNode[] = [];
  const shellExecutionResult = shell && isAgentShellResult(shell.result) ? shell.result : undefined;
  const planReply = publicFinalDialogue(response)?.text;
  const shouldSurfaceModelIdentity = Boolean(response.plan.plannerFailure?.code);
  if (planReply) rows.push(renderPlanReplyRow(planReply, planLabel, renderQuestionActions?.(planReply), "reply"));
  if (!planReply && shouldSurfaceModelIdentity && planLabel) {
    rows.push(renderPlanIdentityRow(planLabel, elapsedSeconds, t, "reply-model"));
  }
  if (vision) {
    rows.push(
      <RunRow
        key="vision"
        icon="vision"
        title={
          vision.status === "analyzed"
            ? t("vision.stepTitle", {
                model: chatModelName(vision.model, vision.provider) || "vision",
              })
            : t("vision.stepTitleSkipped")
        }
        statusTone={vision.status === "analyzed" ? "ok" : vision.status === "error" ? "danger" : "warn"}
        statusLabel={
          vision.status === "analyzed"
            ? t("vision.images", { count: vision.imageCount ?? 0 })
            : vision.status === "error"
              ? t("skillStatus.failed")
              : t("vision.stepUnconfigured")
        }
      >
        {vision.imageNames && vision.imageNames.length > 0 ? (
          <DataLine label={t("vision.images")} value={vision.imageNames.join(", ")} />
        ) : null}
        {vision.source ? (
          <DataLine label={t("vision.source")} value={vision.source === "main" ? t("vision.sourceMain") : t("vision.sourceProfile")} />
        ) : null}
        {vision.status === "analyzed" && vision.usage?.totalTokens ? <DataLine label={t("vision.tokens")} value={String(vision.usage.totalTokens)} /> : null}
        {vision.text ? <OutputBlock label={t("vision.analysis")} value={vision.text} /> : null}
        {vision.error ? <ToolFailure kind="vision" diagnostic={vision.error} /> : null}
        {vision.reason && vision.status !== "analyzed" ? <DataLine label={t("vision.reason")} value={vision.reason} /> : null}
      </RunRow>,
    );
  }
  if (shell?.classification) {
    rows.push(
      <RunRow
        key="shell"
        icon="shell"
        title={shell.classification.command}
        statusTone={shellExecutionResult ? (shellExecutionResult.ok ? "ok" : "danger") : awaitingApproval ? "warn" : riskTone(shell.classification.risk)}
        statusLabel={
          shellExecutionResult
            ? t("shell.exitCodeDuration", { code: shellExecutionResult.exitCode, time: formatDuration(shellExecutionResult.durationSeconds) })
            : awaitingApproval
              ? t("shell.awaitConfirmation")
              : t("shell.riskLevel", { level: shell.classification.risk })
        }
      >
        <DataLine label={t("approval.directory")} value={shell.classification.cwd} />
        <div className="overflow-hidden rounded-md border border-border bg-muted/50 p-3 font-mono text-xs">
          <pre className="whitespace-pre-wrap break-words">{shell.classification.command}</pre>
        </div>
        {shell.classification.reasons.length ? (
          <div className="flex flex-wrap gap-2">
            {shell.classification.reasons.map((reason) => (
              <Badge key={reason} tone="muted" className="max-w-full">
                <span className="truncate">{reason}</span>
              </Badge>
            ))}
          </div>
        ) : null}
        {shellExecutionResult ? (
          <>
            <DataLine label={t("shell.elapsed")} value={formatDuration(shellExecutionResult.durationSeconds)} />
            <OutputBlock label={t("shell.output")} value={shellExecutionResult.stdout} />
            {shellExecutionResult.stdoutTruncated || shellExecutionResult.stderrTruncated ? <span>{t("agent.timeline.toolResultTruncated")}</span> : null}
            {shellExecutionResult.stderr ? <OutputBlock label={t("shell.errorOutput")} value={shellExecutionResult.stderr} danger /> : null}
          </>
        ) : null}
      </RunRow>,
    );
  }
  if (skill) {
    rows.push(
      <RunRow
        key="skill"
        icon="skill"
        title={skill.tool || t("skills.skillCall")}
        statusTone={skillTone(skill)}
        statusLabel={displaySkillStatus(skill.status)}
      >
        <DataLine label={t("skills.tool")} value={skill.tool || "-"} mono />
        <ToolInput value={skill.paramsSummary} />
        {skill.category ? <DataLine label={t("skills.category")} value={skill.category} /> : null}
        {skill.error ? <ToolFailure kind="skill" summary={skill.summary} diagnostic={skill.error} /> : null}
        {skill.result !== undefined ? <PayloadOutputBlock label={t("skills.data")} value={skill.result} /> : null}
      </RunRow>,
    );
  }
  if (approval && approvalAction !== "approve" && approvalAction !== "reject") {
    rows.push(
      <div key="approval-inline">
        <InlineApprovalCard approval={approval} action={approvalAction} onModify={onModifyApproval} />
      </div>,
    );
  } else if (awaitingApproval) {
    rows.push(
      <div key="approval-await" className="flex items-center gap-2 px-1 py-1 text-xs text-warning">
        <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
        <span>{t("approval.awaitingInline")}</span>
      </div>,
    );
  }
  if (shell?.error) {
    rows.push(
      <RunRow key="shell-error" icon="shell" title={t("shell.executionError")} statusTone="danger" statusLabel={t("skillStatus.failed")}>
        <ToolFailure kind="shell" diagnostic={shell.error} />
      </RunRow>,
    );
  }
  if (write) {
    rows.push(
      <RunRow
        key="write"
        icon="plan"
        title={write.tool || t("skills.skillCall")}
        statusTone={stepStatusTone(write.status || "pending")}
        statusLabel={write.status || "write"}
      >
        <DataLine label="Tool" value={write.tool || "-"} mono />
        {write.approvalId ? <DataLine label="Approval" value={write.approvalId} mono /> : null}
        {write.paramsSummary ? <PayloadDataLine label={t("skills.data")} value={write.paramsSummary} /> : null}
        {write.result ? <PayloadOutputBlock label={t("skills.data")} value={write.result} /> : null}
        {write.error ? <ToolFailure kind="write" diagnostic={write.error} /> : null}
      </RunRow>,
    );
  }
  return rows;
}

function renderPlanReplyRow(
  answer: string,
  planLabel: string,
  questionActions?: ReactNode,
  key = "plan-reply",
) {
  return (
    <div key={key} data-chat-reading-id={key} className="px-1 pt-0.5 text-chat-body text-foreground" data-vrcforge-final-reply>
      <div data-chat-quote-content><ChatMarkdown text={answer} /></div>
      {questionActions}
      {planLabel ? <div className="mt-2 text-2xs leading-relaxed text-muted-foreground">{planLabel}</div> : null}
    </div>
  );
}

function renderMissingFinalAnswerNotice(t: typeof i18n.t) {
  return (
    <div
      key="missing-final-answer"
      data-vrcforge-missing-final-answer
      role="status"
      className="mt-2 rounded-lg border border-border bg-muted/30 px-3 py-2 text-sm leading-relaxed text-muted-foreground"
    >
      {t("chat.runtimeTerminal.missingFinalAnswerNotice")}
    </div>
  );
}

function renderPlanIdentityRow(
  planLabel: string,
  elapsedSeconds: number | undefined,
  t: typeof i18n.t,
  key = "plan-model-identity",
) {
  if (!planLabel) {
    return null;
  }
  return (
    <div key={key} className="px-1 text-2xs text-muted-foreground">
      <span>{planLabel}</span>
    </div>
  );
}

export function RunRow({
  readingId,
  icon,
  title,
  statusTone,
  statusLabel,
  children,
  timelineOrder,
  detailCard = false,
  showCompactStatus = false,
  pagination,
}: {
  readingId?: string;
  icon: "shell" | "skill" | "plan" | "vision" | "subagent";
  title: string;
  statusTone: "ok" | "warn" | "danger" | "muted";
  statusLabel: string;
  children: ReactNode;
  timelineOrder?: number;
  detailCard?: boolean;
  showCompactStatus?: boolean;
  pagination?: RuntimeToolPagination;
}) {
  const [open, setOpen] = useState(false);
  const Icon = icon === "shell" ? TerminalSquare : icon === "skill" ? Wrench : icon === "vision" ? Eye : icon === "subagent" ? Bot : ListChecks;
  const compactExecution = icon === "shell" || icon === "skill";
  return (
    <div data-chat-reading-id={readingId} className="min-w-0 text-muted-foreground" style={timelineOrder !== undefined ? { order: timelineOrder } : undefined}>
      <button
        type="button"
        data-activity-toggle
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
        className="group/run flex min-h-8 w-full min-w-0 items-center gap-2 rounded-md px-1 py-1 text-left transition-colors hover:text-foreground focus-visible:text-foreground"
      >
        <Icon className="h-3.5 w-3.5 shrink-0" />
        <span className="min-w-0 truncate text-chat-detail" data-app-tooltip={title}>{title}</span>
        {pagination ? <ToolPageStatus pagination={pagination} /> : null}
        {!compactExecution || showCompactStatus ? <span className={cn("shrink-0 text-xs", statusTone === "danger" ? "text-destructive" : statusTone === "warn" ? "text-warning" : statusTone === "ok" ? "text-success" : "text-muted-foreground")}>
          {statusLabel}
        </span> : null}
        <span className={cn("ml-auto shrink-0 transition-opacity group-hover/run:opacity-100 group-focus-visible/run:opacity-100", open ? "opacity-100" : "opacity-0")}>
          {open ? <ChevronDown className="h-3.5 w-3.5 text-muted-foreground" /> : <ChevronRight className="h-3.5 w-3.5 text-muted-foreground" />}
        </span>
      </button>
      {open ? (
        <div className={cn("mt-1", detailCard ? "mb-2 ml-[11px] border-l border-border/70 pb-1 pl-3" : "space-y-2 rounded-lg bg-muted/40 px-3 py-2 text-xs")}>
          {children}
        </div>
      ) : null}
    </div>
  );
}

function ToolPageStatus({ pagination }: { pagination: RuntimeToolPagination }) {
  const { t } = useTranslation();
  const { offset, returnedItems, totalItems, textLength, totalChars, hasMore, remainingPages } = pagination;
  const count = textLength ?? returnedItems;
  const rangeLabel = textLength !== undefined ? "agent.timeline.toolTextPageRange" :
    totalItems === undefined ? "agent.timeline.toolPageRange" : "agent.timeline.toolPageRangeWithTotal";
  const range = offset !== undefined && count && Number.isSafeInteger(offset + count)
    ? t(rangeLabel, {
      from: offset + 1, to: offset + count, total: totalChars ?? totalItems,
    })
    : "";
  const more = hasMore ? (remainingPages !== undefined
    ? t("agent.timeline.toolPagesRemaining", { count: remainingPages })
    : t("agent.timeline.toolPageHasMore")) : "";
  if (!range && !more) return null;
  return <span data-agent-tool-pagination className="flex min-w-0 flex-wrap items-center gap-x-2 text-xs text-muted-foreground">
    {range ? <span>{range}</span> : null}
    {more ? <span data-agent-tool-pagination-more>{more}</span> : null}
  </span>;
}

export function WorkSegmentRow({
  kind,
  title,
  summaryMeta,
  hasMoreResults,
  statusLabel,
  statusTone,
  showStatus = false,
  openByDefault = false,
  forceOpen = false,
  controlledOpen,
  onOpenChange,
  processHeader = false,
  children,
  collapsedContent,
}: {
  kind: TimelineBatchKind;
  title: string;
  summaryMeta?: string;
  hasMoreResults?: boolean;
  statusLabel: string;
  statusTone: "danger" | "warn" | "muted";
  showStatus?: boolean;
  openByDefault?: boolean;
  forceOpen?: boolean;
  controlledOpen?: boolean;
  onOpenChange?: (open: boolean) => void;
  processHeader?: boolean;
  children?: ReactNode | (() => ReactNode);
  collapsedContent?: ReactNode;
}) {
  const [userOpen, setUserOpen] = useState<boolean | null>(null);
  const open = forceOpen || (controlledOpen ?? userOpen ?? openByDefault);
  return (
    <div className="min-w-0 text-muted-foreground">
      <button
        type="button"
        data-activity-toggle
        aria-expanded={open}
        aria-disabled={forceOpen || undefined}
        disabled={forceOpen}
        onClick={() => {
          if (forceOpen) return;
          const next = !open;
          if (controlledOpen === undefined) setUserOpen(next);
          onOpenChange?.(next);
        }}
        className={cn(
          "group/work-segment flex w-full min-w-0 items-center gap-y-0.5 px-1 text-left transition-colors hover:text-foreground focus-visible:text-foreground",
          kind === "tool" ? "min-h-8 flex-nowrap gap-x-2 overflow-hidden whitespace-nowrap py-1" : "min-h-8 flex-wrap gap-x-2 py-1",
        )}
      >
        {processHeader ? (
          <>
            <span data-chat-turn-elapsed className="inline-flex min-w-0 items-center gap-1.5 text-chat-detail tabular-nums">
              <span className="truncate" data-agent-turn-process-title>{title}</span>
              {open ? <ChevronDown className="h-3.5 w-3.5 shrink-0" /> : <ChevronRight className="h-3.5 w-3.5 shrink-0" />}
            </span>
            {showStatus ? <span data-agent-operation-summary-status className={cn("shrink-0 text-xs", statusTone === "danger" ? "text-destructive" : statusTone === "warn" ? "text-warning" : "text-muted-foreground")}>{statusLabel}</span> : null}
          </>
        ) : (
          <>
            {kind === "command" ? <TerminalSquare className="h-3.5 w-3.5 shrink-0" /> : kind === "tool" || kind === "file_edit" ? <Wrench className="h-3.5 w-3.5 shrink-0" /> : <ListChecks className="h-3.5 w-3.5 shrink-0" />}
            <span className="min-w-0 truncate text-chat-detail" data-agent-tool-group-title>{title}</span>
            {summaryMeta ? <span className="shrink-0 text-xs text-muted-foreground">{summaryMeta}</span> : null}
            {hasMoreResults ? <span data-agent-tool-group-pagination className="shrink-0 text-xs text-muted-foreground">{i18n.t("agent.timeline.toolPageHasMore")}</span> : null}
            {showStatus ? <span data-agent-operation-summary-status className={cn("shrink-0 text-xs", statusTone === "danger" ? "text-destructive" : statusTone === "warn" ? "text-warning" : "text-muted-foreground")}>{statusLabel}</span> : null}
            <span className="shrink-0">
              {open ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
            </span>
          </>
        )}
      </button>
      {open && children ? (
        <div
          className={cn(
            kind === "tool" ? "relative mt-1 pl-6 before:pointer-events-none before:absolute before:inset-y-0 before:left-[11px] before:border-l before:border-border/70 before:content-['']" : "mt-1.5 space-y-1.5",
          )}
          data-agent-process-content
        >
          {typeof children === "function" ? children() : children}
        </div>
      ) : collapsedContent}
    </div>
  );
}

export function InlineApprovalCard({
  approval,
  action,
  onModify,
}: {
  approval: AgentApproval;
  action?: ApprovalActionState;
  onModify?: (approval: AgentApproval, revisionReason?: string, denyReasonCode?: string) => void;
}) {
  const { t } = useTranslation();
  const [revisionOpen, setRevisionOpen] = useState(false);
  const presentation = presentApproval(approval, t);
  const canRequestChanges = Boolean(
    !approval.goalDeliveryId?.trim()
    && approval.taskContext
    && approval.taskContext.approvalRevisionUsed !== true,
  );
  return (
    <div className="space-y-2 rounded-lg border border-warning/30 bg-warning/5 px-3 py-2 text-xs">
      <div className="flex items-start gap-2">
        <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-warning" />
        <div className="min-w-0 flex-1 text-muted-foreground">
          <span className="font-medium text-foreground">{presentation.title}</span>
          {` · ${t("approval.awaitingInline")}`}
        </div>
        {canRequestChanges ? (
          <Button type="button" variant="outline" size="xs" className="shrink-0" disabled={Boolean(action)} onClick={() => setRevisionOpen((current) => !current)}>
            <Pencil className="h-3.5 w-3.5" />
            {action === "modify" ? t("approval.modifying") : t("approval.modify")}
          </Button>
        ) : null}
      </div>
      {revisionOpen && action !== "modify" ? (
        <ApprovalRevisionEditor
          onCancel={() => setRevisionOpen(false)}
          onSubmit={(reason, reasonCode) => {
            setRevisionOpen(false);
            onModify?.(approval, reason, reasonCode);
          }}
        />
      ) : null}
    </div>
  );
}

function riskTone(risk: string): "ok" | "warn" | "danger" | "muted" {
  if (risk === "low") return "ok";
  if (risk === "high") return "warn";
  if (risk === "reject") return "danger";
  return "muted";
}

function stepStatusTone(status: string): "ok" | "warn" | "danger" | "muted" {
  const normalized = status.toLowerCase();
  if (["done", "ok", "empty", "truncated", "completed", "executed", "loaded", "passed"].includes(normalized)) return "ok";
  if (["failed", "error", "rejected", "denied", "not_executed", "partial", "unknown", "rollback_failed", "cancelled", "interrupted"].includes(normalized)) return "danger";
  if (["pending", "planned", "queued", "running", "blocked", "needs_user_action", "awaiting_approval"].includes(normalized)) return "warn";
  return "muted";
}

function skillTone(skill: AgentSkillResult): "ok" | "warn" | "danger" | "muted" {
  const status = String(skill.status || "").toLowerCase();
  if (["executed", "loaded", "done", "ok", "empty", "truncated"].includes(status) && skill.ok !== false) return "ok";
  if (["blocked", "pending", "awaiting_approval", "needs_user_action", "approval_pending"].includes(status)) return "warn";
  if (["failed", "error", "denied", "not_executed", "partial", "unknown", "rollback_failed"].includes(status) || skill.ok === false) return "danger";
  return "muted";
}

function displaySkillStatus(status: string): string {
  const labels: Record<string, string> = {
    executed: i18n.t("agent.executed"),
    loaded: i18n.t("skillStatus.loaded"),
    failed: i18n.t("skillStatus.failed"),
    blocked: i18n.t("skillStatus.blocked"),
  };
  return labels[status] || status || "-";
}

// Keep serialization inside mounted detail components. Folded rows do not need
// a formatted copy of potentially large tool results on every parent render.
function PayloadOutputBlock({ label, value }: { label: string; value: unknown }) {
  return <OutputBlock label={label} value={formatPayload(value)} />;
}

function PayloadDataLine({ label, value }: { label: string; value: unknown }) {
  return <DataLine label={label} value={formatPayload(value)} />;
}

export function formatDuration(totalSeconds: number): string {
  const seconds = Math.max(0, Math.round(totalSeconds));
  if (seconds >= 3600) {
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    return String(hours) + "h" + String(minutes) + "m";
  }
  if (seconds < 60) return String(seconds) + "s";
  const minutes = Math.floor(seconds / 60);
  const rest = seconds % 60;
  return String(minutes) + "m " + String(rest) + "s";
}
