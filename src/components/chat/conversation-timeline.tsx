import { AlertTriangle, Bot, Check, ChevronDown, ChevronRight, CircleStop, Clock, ExternalLink, Eye, Hand, ListChecks, Pencil, TerminalSquare, Wrench } from "lucide-react";
import { createContext, Fragment, ReactNode, useContext, useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import i18n from "../../i18n";
import { presentApproval } from "../../lib/approval-presentation";
import type { AgentApproval, AgentRuntimeResponse, AgentRuntimeRun, AgentShellResult, AgentSkillResult, RuntimeToolPagination } from "../../lib/api";
import {
  buildRuntimeStepResultQueues,
  buildTimelinePresentation,
  chatRunErrorKey,
  hasDurableExecutionEvents,
  isFinalAssistantTimelineEvent,
  isFinalAssistantPresentationEntry,
  isRuntimeAssistantEvent,
  isStepKindAnswer,
  isToolDirectoryInvocation,
  legacyCancelledPlanPlaceholder,
  materializeRuntimeTimeline,
  pendingApprovalFromReceipt,
  publicFinalDialogue,
  runtimeToolDisplayNameKey,
  subAgentTimelineTaskId,
  timelineInvocationDisplayLabel,
  type RuntimeDisplayResponse,
  type RuntimeTerminalNotice,
  type TimelineBatchKind,
  type TimelineInvocation,
  type TimelinePresentationEntry,
} from "../../lib/chat-timeline-presentation";
import type { ApprovalActionState, ChatTimelineEvent, ConversationItem } from "../../lib/chat-types";
import { ChatLinkTitlesContext } from "../../lib/chat-deep-link";
import { normalizeRuntimeOutputTruncation, normalizeRuntimePauseStatus } from "../../lib/chat-streaming";
import { isCancelledRuntimeResponse } from "../../lib/conversation-utils";
import { asRecord, isAgentShellResult } from "../../lib/runtime-parsing";
import { automaticTurnWaitStage, isInterruptedRuntimeTurn, type AutomaticWaitStage } from "../../lib/runtime-run-status";
import { formatLocalMessageTime } from "../../lib/message-time";
import { displaySubAgentStatus, formatSubAgentRouteLabel, subAgentRoleLabel, subAgentStatusTone } from "../../lib/subagent-ui";
import { cn } from "../../lib/utils";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";
import { DataLine } from "../ui/data-line";
import { OutputBlock } from "../ui/output-block";
import { ApprovalRevisionEditor } from "../approvals/approval-revision-editor";
import { asOutfitInspectionResult, OutfitInspectionEvidence } from "../subagents/sub-agent-inspection-report";
import { SubAgentStartRow } from "../subagents/sub-agent-start-row";
import { ChatCaptureResourcePreview, ChatCaptureThumbnail, ChatMarkdown } from "./chat-markdown";
import { ChatImagePreview, type ChatImageSource } from "./chat-image-preview";
import { asDirectoryResult, DirectoryToolResult } from "./directory-tool-result";
import { UserActionSummaryDetails } from "./agent-question-card";
import { ChatToolDetail } from "./chat-tool-detail";

export const TimelineApprovalRuns = createContext<readonly AgentRuntimeRun[] | undefined>(undefined);
export const ToolDiagnosticsContext = createContext(false);

type AgentTimelineStep = NonNullable<AgentRuntimeResponse["steps"]>[number] & {
  actionId?: string;
  result?: unknown;
  outcome?: Record<string, unknown>;
  error?: string;
  historical?: boolean;
};

type InterleavedUserMessage = Extract<ConversationItem, { type: "user" }>;
type TimedDialogueRow = { id: string; timestamp: string; row: ReactNode; alreadyInProcess?: boolean };

export type SharedTurnProcess = {
  first: boolean;
  last: boolean;
  live: boolean;
  waiting?: boolean;
  open: boolean;
  failures: number;
  elapsedSeconds?: number;
  liveStartedAt?: number;
  segmentIndex?: number;
  segmentCount?: number;
  managedByContainer?: boolean;
  onOpenChange: (open: boolean) => void;
};

export type OrderedAgentStep = {
  step: AgentTimelineStep;
  sourceIndex: number;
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
  elapsedSeconds,
  hideTurnMetadata = false,
  sharedProcess,
  activeSubAgentEvents,
  automaticWait,
  questionRows,
  interleavedUserMessages = [],
  interleavedUsersExpanded = false,
  historyOpen,
  onInterleavedUsersExpandedChange,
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
  elapsedSeconds?: number;
  hideTurnMetadata?: boolean;
  sharedProcess?: SharedTurnProcess;
  activeSubAgentEvents?: ReadonlyMap<string, string>;
  automaticWait?: AutomaticWaitStage | null;
  questionRows?: TimedDialogueRow[];
  interleavedUserMessages?: InterleavedUserMessage[];
  interleavedUsersExpanded?: boolean;
  historyOpen?: boolean;
  onInterleavedUsersExpandedChange?: (expanded: boolean) => void;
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
  const visibleActiveChild = (sharedProcess?.open ?? live)
    && response.timeline?.some((event) => event.kind === "subagent" && event.id && activeSubAgentEvents?.has(event.id));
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
      waiting: Boolean(wait),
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
      interleavedUsersExpanded,
      historyOpen,
      onInterleavedUsersExpandedChange,
      renderInterleavedUserMessage,
      onOpenChatById,
      onOpenSubAgent,
      renderQuestionActions,
      captureText: response.plan.reply,
    },
  );
  const shouldSurfaceModelIdentity = Boolean(response.plan.plannerFailure?.code);
  const missingFinalAnswer = response.plan.reason === "native_final_answer_missing";
  if (durableRows.length) {
    const rows = [...durableRows];
    const orderedSteps = normalizeAgentSteps(response.steps);
    const hasDurableExecution = hasDurableExecutionEvents(durableTimeline);
    if (!hasDurableExecution && orderedSteps.length) {
      rows.push(...buildAgentTimelineRowsFromSteps({
        steps: orderedSteps,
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
  const orderedSteps = normalizeAgentSteps(response.steps);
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
  const hasProcessHeader = cancelled && rows.length > 0;
  if (hasProcessHeader) {
    const processRows = rows.splice(0);
    rows.push(
      sharedProcess ? sharedProcess.open && <div key="agent-turn-process" data-agent-process-content>{processRows}</div> :
      <div key="agent-turn-process" data-agent-turn-process-group>
        <WorkSegmentRow kind="process" title={turnProcessDisplayTitle(elapsedSeconds, t)} statusLabel="" statusTone="muted" processHeader>
          {processRows}
        </WorkSegmentRow>
      </div>,
    );
  }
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
    if (!hasProcessHeader && Number.isFinite(elapsedSeconds)) fallbackRows.unshift(renderTurnElapsed(elapsedSeconds!));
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

/** One gallery per turn. Each receipt keeps its own set of camera views. */
function buildCaptureImageRows(steps: AgentRuntimeResponse["steps"] = [], alreadyRendered = "", events: ChatTimelineEvent[] = []): ReactNode[] {
  const receipts: CaptureReceipt[] = [];
  const seen = new Set<string>();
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
    const result = value as { captures?: unknown[]; preview?: unknown; angle?: unknown } | undefined;
    if (!result || typeof result !== "object") continue;
    const images: CaptureImage[] = [];
    for (const capture of Array.isArray(result.captures) ? result.captures : [result]) {
      if (!capture || typeof capture !== "object") continue;
      const { preview, angle } = capture as { preview?: Record<string, unknown>; angle?: unknown };
      const uri = String(preview?.resourceUri || "");
      if (preview?.schema !== "vrcforge.scene_capture_preview.v1" || preview?.mimeType !== "image/png"
        || !/^vrcforge:\/\/scene-capture-preview\/[0-9a-f-]+\?/i.test(uri)
        || seen.has(uri) || alreadyRendered.includes(uri)) continue;
      seen.add(uri);
      images.push({ uri, angle: typeof angle === "string" ? angle.replace(/[\[\]\r\n]/g, " ").trim() : "" });
    }
    if (images.length) receipts.push({ images, timestamp });
  }
  return receipts.length ? [<CaptureImageActivity key={receipts[0].images[0].uri} receipts={receipts} />] : [];
}

function CaptureImageActivity({ receipts }: { receipts: CaptureReceipt[] }) {
  const { t, i18n } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const [preview, setPreview] = useState<ChatImageSource | null>(null);
  const [resourcePreview, setResourcePreview] = useState<{ uri: string; label: string; request: number } | null>(null);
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
  const labeledImages = groups.flatMap((group) => group.images);
  return <div data-agent-capture-images className="rounded-lg border border-border/50 bg-muted/20 px-2.5 py-1 text-sm">
    <div className="flex flex-wrap items-center gap-x-3">
      <button type="button" className="flex items-center gap-2 rounded-sm py-2 text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring" aria-expanded={expanded} onClick={() => setExpanded(value => !value)}>
        <Eye className="h-4 w-4" /><span>{t("vision.images")} · {labeledImages.length}</span>
        {expanded ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
      </button>
      {labeledImages.map(image => (
        <button key={image.uri} type="button" aria-haspopup="dialog" data-agent-capture-link
          className="rounded-sm text-primary underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          onClick={() => setResourcePreview(current => ({ ...image, request: (current?.request ?? 0) + 1 }))}>
          {image.label}
        </button>
      ))}
    </div>
    {expanded ? <div className="space-y-3 pb-2">
      {groups.map(group => <section key={group.images[0].uri} data-agent-capture-receipt className="border-t border-border pt-2">
        {groups.length > 1 ? <h3 className="mb-2 flex items-baseline gap-2 text-xs font-medium">
          <span>{group.heading}</span>
          {group.time ? <span className="font-normal text-muted-foreground">{group.time}</span> : null}
        </h3> : null}
        <div className="grid grid-cols-[repeat(auto-fill,minmax(min(100%,8.5rem),1fr))] gap-2">
          {group.images.map(image => <div key={image.uri} data-agent-capture-image className="min-w-0">
            <ChatCaptureThumbnail uri={image.uri} alt={image.label} className="h-24" onOpen={image => {
              setResourcePreview(null);
              setPreview(image);
            }} />
            <div className="mt-1 break-words text-xs text-muted-foreground">{image.caption}</div>
          </div>)}
        </div>
      </section>)}
    </div> : null}
    {preview ? <ChatImagePreview {...preview} onClose={() => setPreview(null)} /> : null}
    {resourcePreview ? <ChatCaptureResourcePreview key={resourcePreview.request} uri={resourcePreview.uri} alt={resourcePreview.label} onClose={() => setResourcePreview(null)} /> : null}
  </div>;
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
    interleavedUsersExpanded?: boolean;
    historyOpen?: boolean;
    onInterleavedUsersExpandedChange?: (expanded: boolean) => void;
    renderInterleavedUserMessage?: (message: InterleavedUserMessage) => ReactNode;
    onOpenChatById?: (chatId: string) => void;
    onOpenSubAgent?: (taskId: string) => void;
    captureText?: string;
    renderQuestionActions?: (reply: string) => ReactNode;
  } = {},
): ReactNode[] {
  const presentation = options.presentation ?? buildTimelinePresentation(events, elapsedSeconds);
  const permanentRows = (options.questionRows || []).map(message => ({ ...message, permanent: true }));
  const steeringRows = (options.interleavedUserMessages || []).map(message => ({
    id: message.id, timestamp: message.createdAt, permanent: false, alreadyInProcess: false,
    row: options.renderInterleavedUserMessage?.(message) || (
      <div data-chat-steering-message={message.id} className="flex justify-end">
        <div className="max-w-[78%] rounded-2xl bg-primary/[0.14] px-4 py-2 text-chat-body text-foreground dark:bg-primary/20">{message.text}</div>
      </div>
    ),
  }));
  const interleavedMessages = [...steeringRows, ...permanentRows]
    .sort((left, right) => parseTimelineTime(left.timestamp) - parseTimelineTime(right.timestamp));
  if (!presentation.entries.length && options.processSupplement == null) {
    const dialogueRows: ReactNode[] = interleavedMessages.map(({ id, row }) => <Fragment key={id}>{row}</Fragment>);
    if (!options.sharedProcess && Number.isFinite(options.processTitleElapsed)) {
      dialogueRows.unshift(renderTurnElapsed(options.processTitleElapsed!));
    }
    return dialogueRows;
  }
  const resultQueues = buildRuntimeStepResultQueues(steps);
  const publicText = [options.captureText || "", ...events.filter(event => event.kind === "assistant" && !isRuntimeAssistantEvent(event))
    .map(event => event.payload.summary || "")].join("\n");
  const takeFullResult = (invocation: TimelineInvocation): unknown => {
    if (!invocation.actionId) return undefined;
    const queue = resultQueues.get(invocation.actionId);
    if (!queue?.length) return undefined;
    const result = queue.shift();
    if (!queue.length) resultQueues.delete(invocation.actionId);
    return result;
  };
  const rows: ReactNode[] = [];
  const processRows: ReactNode[] = [];
  const collapsedRows: ReactNode[] = [];
  let nextInterleavedMessage = 0;
  const appendMessagesBefore = (timestamp: string) => {
    const eventTime = parseTimelineTime(timestamp);
    while (nextInterleavedMessage < interleavedMessages.length) {
      const message = interleavedMessages[nextInterleavedMessage];
      if (parseTimelineTime(message.timestamp) > eventTime) break;
      flushToolCalls();
      const row = <Fragment key={message.id}>{message.row}</Fragment>;
      if (!message.alreadyInProcess) processRows.push(row);
      if (message.permanent) collapsedRows.push(row);
      nextInterleavedMessage += 1;
    }
  };
  const processInvocations: TimelineInvocation[] = [];
  let pendingCalls: Array<{ invocation: TimelineInvocation; detail: unknown }> = [];
  const flushToolCalls = () => {
    if (!pendingCalls.length) return;
    const calls = pendingCalls;
    pendingCalls = [];
    processRows.push(
      <div key={`tools-${calls[0].invocation.id}`} data-agent-tool-call-group>
        <WorkSegmentRow
          kind="tool"
          title={[...new Set(calls.map(({ invocation }) => invocationOperationTitle(invocation, i18n.t, true)))].slice(0, 2).join(" · ")}
          summaryMeta={i18n.t("agent.timeline.callTools", { count: calls.length })}
          hasMoreResults={calls.some(({ invocation }) => invocation.pagination?.hasMore)}
          statusLabel={historicalFailureLabel(calls.map(({ invocation }) => invocation))}
          showStatus={calls.some(({ invocation }) => ["failed", "error"].includes(invocation.status.toLowerCase()))}
          statusTone="muted"
          scrollable={calls.length > 5}
        >
          {() => calls.map(({ invocation, detail }) => renderDirectTimelineInvocation(invocation, detail, options))}
        </WorkSegmentRow>
      </div>,
    );
  };
  const includeAssistant = options.includeAssistant !== false;
  const turnElapsed = options.processTitleElapsed ?? elapsedSeconds ?? presentation.elapsedSeconds;
  const finalAssistant = [...presentation.entries].reverse().find(isFinalAssistantPresentationEntry);
  for (let index = 0; index < presentation.entries.length; index++) {
    const entry = presentation.entries[index];
    appendMessagesBefore(entry.startedAt);
    if (entry.type === "subagent") {
      flushToolCalls();
      const start = entry.event;
      if (start.payload.status === "started" && start.payload.dispatchBatchId && subAgentTimelineTaskId(start) && options.onOpenSubAgent) {
        const starts = [start];
        const nextUser = interleavedMessages[nextInterleavedMessage];
        for (let nextIndex = index + 1; nextIndex < presentation.entries.length; nextIndex++) {
          const next = presentation.entries[nextIndex];
          if (next.type !== "subagent" || next.event.payload.status !== "started" || !subAgentTimelineTaskId(next.event)
            || next.event.payload.dispatchBatchId !== start.payload.dispatchBatchId
            || next.event.turnId !== start.turnId || next.event.clientTurnId !== start.clientTurnId || next.event.sessionId !== start.sessionId
            || (nextUser && parseTimelineTime(nextUser.timestamp) <= parseTimelineTime(next.startedAt))) break;
          starts.push(next.event);
        }
        if (starts.length > 1) {
          processRows.push(<SubAgentStartRow key={entry.id} events={starts} onOpen={options.onOpenSubAgent} />);
          index += starts.length - 1;
          continue;
        }
      }
      processRows.push(<SubAgentTimelineRow key={entry.id} event={entry.event} activeStatus={options.activeSubAgentEvents?.get(entry.id)} onOpenSubAgent={options.onOpenSubAgent} />);
      continue;
    }
    if (entry.type === "subagent_dispatch") {
      flushToolCalls();
      processInvocations.push(entry.invocation);
      const resuming = entry.invocation.label === "vrcforge_resume_subagent";
      const cannotResume = resuming && entry.invocation.summary === "this sub-agent role does not support history resume.";
      processRows.push(<RunRow key={entry.id} icon="subagent"
        title={i18n.t(resuming ? "chat.childResumeFailed" : "chat.childStartFailed")}
        statusTone={stepStatusTone(entry.invocation.status)} statusLabel="">
        <p>{i18n.t(cannotResume ? "chat.childCannotResume" : "chat.childDispatchHelp")}</p>
        {entry.invocation.detailRef ? <LoadedInvocationOutput invocation={entry.invocation} locator={entry.invocation.detailRef} />
          : <ToolDiagnostics value={takeFullResult(entry.invocation) ?? entry.invocation.summary} />}
      </RunRow>);
      continue;
    }
    if (entry.type === "context_compaction") {
      flushToolCalls();
      processRows.push(
        <div key={entry.id} data-agent-context-compaction className="flex items-center gap-1.5 px-1 text-xs text-muted-foreground">
          <Check className="h-3.5 w-3.5" aria-hidden="true" />
          <span>{i18n.t("compact.autoCompleted")}</span>
        </div>,
      );
      continue;
    }
    if (entry.type === "assistant") {
      flushToolCalls();
      if (!includeAssistant) continue;
      if (entry.id === finalAssistant?.id) {
        rows.push(renderFinalAssistantRow(entry, options.renderQuestionActions?.(entry.text)));
      } else {
        processRows.push(
          <div key={entry.id} className="space-y-1 px-1 text-chat-body" data-chat-quote-content>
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
        && ["started", "running", "pending"].includes(storedInvocation.status.toLowerCase())
        ? { ...storedInvocation, status: "interrupted" }
        : storedInvocation;
      processInvocations.push(invocation);
      const detail = takeFullResult(invocation);
      if (invocation.kind === "process"
        || (["needs_user_action", "awaiting_approval"].includes(invocation.status) && pendingApprovalFromReceipt(detail))) {
        flushToolCalls();
        processRows.push(renderDirectTimelineInvocation(invocation, detail, options));
      } else {
        pendingCalls.push({ invocation, detail });
      }
    }
  }
  flushToolCalls();
  // The process fold is unshifted ahead of the final reply, so rows sent after
  // that reply must join `rows` directly instead of the fold.
  const finalReplyTime = parseTimelineTime(finalAssistant?.startedAt);
  while (nextInterleavedMessage < interleavedMessages.length) {
    const message = interleavedMessages[nextInterleavedMessage];
    const row = <Fragment key={message.id}>{message.row}</Fragment>;
    if (parseTimelineTime(message.timestamp) > finalReplyTime) rows.push(row);
    else {
      if (!message.alreadyInProcess) processRows.push(row);
      if (message.permanent) collapsedRows.push(row);
    }
    nextInterleavedMessage += 1;
  }
  if (options.processSupplement != null) {
    processRows.push(<Fragment key="agent-process-supplement">{options.processSupplement}</Fragment>);
  }
  if (processRows.length) {
    const group = options.sharedProcess ? (
      options.sharedProcess.open ? <div key="agent-turn-process" className="space-y-1.5" data-agent-process-content>{processRows}</div> : <Fragment key="closed-process">{collapsedRows}</Fragment>
    ) : (
      <div key="agent-turn-process" data-agent-turn-process-group>
        <WorkSegmentRow
          kind="process"
          title={turnProcessDisplayTitle(turnElapsed, i18n.t)}
          statusLabel={historicalFailureLabel(processInvocations)}
          showStatus={processInvocations.some((invocation) => ["failed", "error", "denied", "not_executed", "partial", "unknown", "rollback_failed"].includes(invocation.status.toLowerCase()))}
          statusTone="muted"
          openByDefault={false}
          forceOpen={Boolean(options.live)}
          controlledOpen={options.historyOpen ?? (interleavedMessages.length ? options.interleavedUsersExpanded : undefined)}
          onOpenChange={options.onInterleavedUsersExpandedChange}
          collapsedContent={collapsedRows}
          processHeader
        >
          {processRows}
        </WorkSegmentRow>
      </div>
    );
    rows.unshift(group);
  } else if (!options.sharedProcess && options.renderElapsed && Number.isFinite(turnElapsed)) {
    rows.unshift(renderTurnElapsed(turnElapsed!));
  }
  if (options.providerLine && finalAssistant) {
    rows.push(<div key="agent-turn-provider" className="mt-2 px-1 text-2xs leading-relaxed text-muted-foreground/75">{options.providerLine}</div>);
  }
  rows.push(...buildCaptureImageRows(steps, publicText, events));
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
    {routeLabel ? (
      <span className="min-w-0 truncate text-2xs text-muted-foreground/85" data-subagent-assigned-model>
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

function renderFinalAssistantRow(entry: Extract<TimelinePresentationEntry, { type: "assistant" }>, questionActions?: ReactNode): ReactNode {
  return questionActions ? renderPlanReplyRow(entry.text, "", questionActions, entry.id) : (
    <div key={entry.id} className="space-y-1 px-1 pt-0.5 text-chat-body text-foreground" data-chat-quote-content data-vrcforge-final-reply>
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
      <p className="break-words">{notice.text}</p>
      <ToolDiagnostics value={notice.diagnostics} />
    </div>
  );
}

function parseTimelineTime(value?: string): number {
  const timestamp = value ? Date.parse(value) : Number.NaN;
  return Number.isFinite(timestamp) ? timestamp : Number.POSITIVE_INFINITY;
}

const CONVERSATION_JUMP_TOOLS = ["vrcforge_send_message", "vrcforge_followup_task", "vrcforge_create_conversation"];
const OUTFIT_INSPECTION_TOOL = "vrcforge_inspect_outfit_package";

function conversationResultChatId(detail: unknown): string {
  if (!detail || typeof detail !== "object") return "";
  const record = detail as { chatId?: unknown; result?: { chatId?: unknown } };
  const direct = typeof record.chatId === "string" ? record.chatId.trim() : "";
  const nested = record.result && typeof record.result.chatId === "string" ? record.result.chatId.trim() : "";
  return direct || nested;
}

function renderDirectTimelineInvocation(
  invocation: TimelineInvocation,
  detail: unknown,
  { activeApprovalId, approvalRuns, onOpenChatById }: {
    activeApprovalId?: string;
    approvalRuns?: readonly AgentRuntimeRun[];
    onOpenChatById?: (chatId: string) => void;
  },
): ReactNode {
  if (invocation.kind === "process") {
    const commentary = invocation.summary || invocation.label;
    return (
      <div
        key={invocation.id}
        data-agent-timeline-invocation="process"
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
  const danger = ["failed", "error", "denied", "not_executed", "partial", "unknown", "rollback_failed"].includes(invocation.status.toLowerCase());
  const halted = ["interrupted", "cancelled", "canceled", "rejected", "rolled_back"].includes(invocation.status.toLowerCase());
  const showToolFailure = invocation.kind === "tool" && danger;
  return (
    <RunRow
      key={invocation.id}
      icon={workBatchIcon(invocation.kind)}
      title={[invocationOperationTitle(invocation, i18n.t), invocationTarget(detail)].filter(Boolean).join(" · ")}
      statusTone={danger ? "danger" : halted ? "muted" : ["started", "running", "pending", "prepared", "awaiting_approval"].includes(invocation.status.toLowerCase()) ? "warn" : "ok"}
      statusLabel={showToolFailure ? i18n.t("skillStatus.failed") : invocation.status === "pending"
        ? i18n.t("chat.runtimeTerminal.operationAwaitingResult") : invocation.status}
      showCompactStatus={showToolFailure}
      pagination={invocation.pagination}
      detailCard
    >
      {invocation.detailRef ? <LoadedInvocationOutput invocation={invocation} locator={invocation.detailRef} onOpenChatById={onOpenChatById} />
        : <InvocationOutput invocation={invocation} detail={detail} onOpenChatById={onOpenChatById} />}
    </RunRow>
  );
}

function TimelineApprovalReceipt({invocation, detail, pendingApproval, activeApprovalId, approvalRuns, onOpenChatById}: {
  invocation: TimelineInvocation; detail: unknown; pendingApproval: AgentApproval; activeApprovalId?: string;
  approvalRuns?: readonly AgentRuntimeRun[]; onOpenChatById?: (id: string) => void;
}) {
  const contextRuns = useContext(TimelineApprovalRuns);
  const presentation = presentApproval(pendingApproval, i18n.t);
  const matchingRuns = (approvalRuns ?? contextRuns)?.filter(run => run.approvalId === pendingApproval.id);
  const applied = matchingRuns?.find(run => run.event === "approval_applied");
  const failed = matchingRuns?.some(run => run.event === "approval_failed");
  const rejected = matchingRuns?.some(run => run.status === "denied" || run.status === "rejected");
  const approved = matchingRuns?.some(run => run.event === "approval_approved");
  const pending = !applied && !failed && !rejected && !approved && activeApprovalId === pendingApproval.id;
  const statusKey = failed ? "skillStatus.failed"
    : rejected ? "agent.rejected"
    : (applied?.completionStatus === "ok" || applied?.completionStatus === "done") ? "approval.receiptApplied"
    : approved ? "approval.receiptApproved"
    : pending ? "approval.needsApproval" : "approval.requestTitle";
  return (
    <RunRow
      icon={workBatchIcon(invocation.kind)}
      title={presentation.title}
      statusTone={failed ? "danger" : statusKey === "approval.receiptApplied" ? "ok" : pending ? "warn" : "muted"}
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

function LoadedInvocationOutput({ invocation, locator, onOpenChatById }: {
  invocation: TimelineInvocation; locator: NonNullable<TimelineInvocation["detailRef"]>; onOpenChatById?: (id: string) => void;
}) {
  return <ChatToolDetail key={JSON.stringify(locator)} locator={locator} status={invocation.status}>
    {step => <InvocationOutput invocation={invocation} detail={step.result ?? step}
      input={step.arguments ?? step.input ?? step.params ?? step.paramsSummary} onOpenChatById={onOpenChatById} />}
  </ChatToolDetail>;
}

function InvocationOutput({ invocation, detail, input, onOpenChatById }: {
  invocation: TimelineInvocation; detail: unknown; input?: unknown; onOpenChatById?: (id: string) => void;
}) {
  const jumpChatId = onOpenChatById && CONVERSATION_JUMP_TOOLS.some(name => invocation.label.includes(name))
    ? conversationResultChatId(detail) : "";
  const internalControl = isToolDirectoryInvocation(invocation.label);
  return <>
    {input !== undefined && (internalControl ? <ToolDiagnostics value={input} />
      : <pre className="overflow-auto whitespace-pre-wrap">{formatPayload(input)}</pre>)}
    <InvocationDetailCard invocation={invocation} detail={detail} />
    {jumpChatId && <button type="button" className="inline-flex items-center gap-1 text-xs text-muted-foreground hover:underline"
      data-open-conversation={jumpChatId} onClick={() => onOpenChatById?.(jumpChatId)}>
      <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />{i18n.t("chat.openConversation")}
    </button>}
  </>;
}

// Use the persisted result's explicit path, never its prose or file contents,
// to identify the object. The full path remains in the expandable detail.
function invocationTarget(detail: unknown): string {
  if (!detail || typeof detail !== "object" || !("path" in detail)) return "";
  const path = (detail as { path?: unknown }).path;
  return typeof path === "string" ? path.trim().replace(/\\/g, "/").split("/").filter(Boolean).pop() || "" : "";
}

function invocationOperationTitle(invocation: TimelineInvocation, t: typeof i18n.t, compact = false): string {
  if (invocation.label === OUTFIT_INSPECTION_TOOL) return t("subagent.inspection.scanActivity");
  const publicName = runtimeToolDisplayNameKey(invocation.label);
  if (publicName) return t(publicName);
  const tool = timelineInvocationDisplayLabel(invocation.label);
  const normalizedStatus = invocation.status.toLowerCase();
  if (!compact && normalizedStatus === "prepared") return t("agent.timeline.preparedTool", { tool });
  if (!compact && ["failed", "error"].some((value) => normalizedStatus.includes(value))) {
    return invocation.kind === "tool" && ["failed", "error"].includes(normalizedStatus)
      ? tool
      : t("agent.timeline.failedTool", { tool });
  }
  if (!compact && ["started", "running", "pending"].includes(normalizedStatus)) {
    return t("agent.timeline.runningTool", { tool });
  }
  if (compact && invocation.kind === "command") return t("agent.timeline.runCommand");
  if (compact && invocation.kind === "file_edit") return t("agent.timeline.editFile");
  if (compact && invocation.kind === "subagent") return t("agent.timeline.runSubagent");
  switch (tool) {
    case "read_text_file": return t("agent.timeline.readFile");
    case "list_directory": return t("agent.timeline.listDirectory");
    case "find_files": return t("agent.timeline.findFiles");
    case "search_text": return t("agent.timeline.searchText");
    case "edit_file": return t("agent.timeline.editFile");
    case "write_file": return t("agent.timeline.writeFile");
    case "delete_path": return t("agent.timeline.deletePath");
    case "move_path": return t("agent.timeline.movePath");
    case "apply_patch": return t("agent.timeline.applyPatch");
    case "execute_shell": return t("agent.timeline.runCommand");
    case "delegate_subagent": return t("agent.timeline.runSubagent");
    default: return compact ? t("agent.callTool") : t("agent.timeline.callTool", { tool });
  }
}

function historicalFailureLabel(invocations: TimelineInvocation[]): string {
  const count = invocations.filter((invocation) => ["failed", "error"].includes(invocation.status.toLowerCase())).length;
  return count ? i18n.t("agent.timeline.failureRecords", { count }) : "";
}

function turnProcessDisplayTitle(
  elapsedSeconds: number | undefined,
  t: typeof i18n.t,
): string {
  if (!Number.isFinite(elapsedSeconds)) return t("agent.turnDuration", { duration: "—" });
  const seconds = Math.max(0, Math.round(elapsedSeconds!));
  const minutes = Math.floor(seconds / 60);
  const hours = Math.floor(minutes / 60);
  const duration = hours > 0 ? t("format.hoursMinutes", { h: hours, m: minutes % 60 })
    : minutes > 0 ? t("format.minutesSeconds", { m: minutes, s: seconds % 60 }) : t("format.seconds", { n: seconds });
  return t("agent.turnDuration", { duration });
}

function renderTurnElapsed(elapsedSeconds: number) {
  return <div key="turn-elapsed" data-chat-turn-elapsed className="px-1 text-chat-detail text-muted-foreground tabular-nums">
    {turnProcessDisplayTitle(elapsedSeconds, i18n.t)}
  </div>;
}

export function SharedTurnProcessHeader({ process }: { process: SharedTurnProcess }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!process.liveStartedAt) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [process.liveStartedAt]);
  const seconds = process.liveStartedAt ? (process.elapsedSeconds ?? 0) + Math.max(0, (now - process.liveStartedAt) / 1000) : process.elapsedSeconds;
  return <div data-agent-turn-process-group>
    <WorkSegmentRow kind="process" title={turnProcessDisplayTitle(seconds, i18n.t)}
      statusLabel={i18n.t("agent.timeline.failureRecords", {count: process.failures})} showStatus={process.failures > 0}
      statusTone="muted" processHeader forceOpen={process.live}
      controlledOpen={process.open} onOpenChange={process.onOpenChange} />
  </div>;
}

export function SharedTurnContinuationAnchor({ segmentIndex }: { segmentIndex: number }) {
  const { t } = useTranslation();
  return (
    <div
      className="flex items-center gap-1.5 px-1 text-2xs text-muted-foreground/80"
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
      <span className="text-muted-foreground/75">{providerLine}</span>
    </div>
  );
}

function InvocationDetailCard({ invocation, detail }: { invocation: TimelineInvocation; detail?: unknown }) {
  const normalizedStatus = invocation.status.toLowerCase();
  const danger = ["failed", "error", "denied", "not_executed", "partial", "unknown", "rollback_failed"].includes(normalizedStatus);
  const running = ["started", "running", "pending", "awaiting_approval"].includes(normalizedStatus);
  const stoppedLabel = normalizedStatus === "interrupted" ? i18n.t("subagent.statusInterrupted")
    : ["cancelled", "canceled"].includes(normalizedStatus) ? i18n.t("subagent.statusCancelled")
    : normalizedStatus === "rejected" ? i18n.t("agent.rejected") : "";
  const succeeded = ["ok", "done", "empty", "truncated", "completed", "success", "succeeded", "applied", "executed"].includes(normalizedStatus);
  const shellOutput = danger ? asAgentShellResult(detail) : undefined;
  const detailValue = detail ?? invocation.summary;
  const internalControl = isToolDirectoryInvocation(invocation.label);
  const pendingResult = normalizedStatus === "pending" && invocation.kind === "tool";
  const titleInPlainLanguage = runtimeToolDisplayNameKey(invocation.label);
  const inspection = invocation.label === OUTFIT_INSPECTION_TOOL
    ? asOutfitInspectionResult(detail) : null;
  const directory = invocation.label === "vrcforge_list_directory" || invocation.label === "list_directory"
    ? asDirectoryResult(detail) : null;
  const title = directory ? i18n.t("agent.timeline.listDirectory") : invocation.kind === "command"
    ? "Shell"
    : invocation.kind === "file_edit"
      ? "File edit"
      : invocation.kind === "subagent"
        ? "Sub-agent"
        : "Tool";
  const status = normalizedStatus === "prepared" ? i18n.t("chat.runtimePhase.preparing") : stoppedLabel || (danger
    ? i18n.t("skillStatus.failed")
    : running
      ? pendingResult ? i18n.t("chat.runtimeTerminal.operationAwaitingResult") : invocation.status
      : succeeded ? i18n.t("step.done") : invocation.status);
  return (
    <div
      data-agent-invocation-output-card
      className="min-w-0 overflow-hidden rounded-lg border border-border bg-muted/70"
    >
      <div className="px-2 pb-1 pt-1.5 text-chat-detail leading-5 text-muted-foreground">{title}</div>
      <div className="app-scrollbar max-h-[208px] overflow-auto overscroll-contain px-2 py-2 font-mono text-chat-detail leading-5 text-muted-foreground select-text">
        {(!directory || danger) && !titleInPlainLanguage
          ? <div className="whitespace-pre-wrap break-words">{invocation.label}</div> : null}
        {danger ? (
          <>
            <ToolFailure kind={shellOutput || invocation.kind === "command" ? "shell" : invocation.kind === "file_edit" ? "write" : "skill"}
              diagnostic={detailValue} tool={invocation.label} />
            {shellOutput?.stdout ? <OutputBlock label={i18n.t("shell.output")} value={shellOutput.stdout} /> : null}
            {shellOutput?.stderr ? <OutputBlock label={i18n.t("shell.errorOutput")} value={shellOutput.stderr} danger /> : null}
          </>
        ) : pendingResult ? (
          <>
            <p className="whitespace-normal font-sans">{i18n.t("chat.runtimeTerminal.operationAwaitingResult")}</p>
            <ToolDiagnostics value={detailValue} />
          </>
        ) : internalControl ? <ToolDiagnostics value={detailValue} /> : directory ? (
          <>
            <DirectoryToolResult result={invocation.pagination ? { ...directory, hasMore: false } : directory} />
            <ToolDiagnostics value={detail} />
          </>
        ) : inspection ? (
          <div className="mt-3 font-sans">
            <OutfitInspectionEvidence inspection={inspection} />
            <ToolDiagnostics value={detail} />
          </div>
        ) : <pre className="mt-3 whitespace-pre">{detail !== undefined ? formatPayload(detail)
          : invocation.summary || (invocation.kind === "command" ? `$ ${invocation.label}` : "-")}</pre>}
      </div>
      <div
        className={cn(
          "flex items-center justify-end gap-1.5 px-2 py-1.5 text-chat-detail leading-5",
          danger ? "text-destructive" : running ? "text-warning" : "text-muted-foreground",
        )}
      >
        {danger ? <AlertTriangle className="h-3.5 w-3.5" aria-hidden="true" /> : stoppedLabel ? <CircleStop className="h-3.5 w-3.5" aria-hidden="true" /> : succeeded ? <Check className="h-3.5 w-3.5" aria-hidden="true" /> : null}
        <span>{status}</span>
      </div>
    </div>
  );
}

function ToolDiagnostics({ value }: { value?: unknown }) {
  const enabled = useContext(ToolDiagnosticsContext);
  if (!enabled || value == null || value === "") return null;
  return <details data-chat-tool-diagnostics className="text-xs">
    <summary className="cursor-pointer">{i18n.t("chat.toolFailure.diagnostics")}</summary>
    <pre className="whitespace-pre-wrap break-words">{formatPayload(value)}</pre>
  </details>;
}

function ToolFailure({ kind, diagnostic, tool }: { kind: "shell" | "vision" | "skill" | "write"; diagnostic?: unknown; tool?: string }) {
  const record = diagnostic && typeof diagnostic === "object" ? diagnostic as { errorCode?: unknown; code?: unknown } : undefined;
  const code = record?.errorCode ?? record?.code;
  const fallback = i18n.t(`chat.toolFailure.${tool === "vrcforge_read_conversation" ? "conversationHistory" : kind}`);
  const explanation = typeof code === "string" ? i18n.t(chatRunErrorKey(code), { defaultValue: fallback }) : fallback;
  return <>
    <p className="my-2 whitespace-normal font-sans">{explanation}</p>
    <UnityWriteOwnerDetails receipt={diagnostic} />
    <ToolDiagnostics value={diagnostic} />
  </>;
}

function UnityWriteOwnerDetails({ receipt }: { receipt: unknown }) {
  const titles = useContext(ChatLinkTitlesContext);
  const result = asRecord(receipt);
  const cause = asRecord(result?.cause);
  const owner = asRecord(result?.writeOwner) ?? asRecord(asRecord(result?.editorState)?.writeOwner)
    ?? asRecord(cause?.writeOwner) ?? asRecord(asRecord(cause?.editorState)?.writeOwner);
  if (!owner) return null;
  const t = i18n.t;
  const unknown = t("chat.unityWriteOwner.unknown");
  const value = (entry: unknown) => typeof entry === "string" && entry ? entry : undefined;
  const chatId = value(owner.chatId);
  const tool = value(owner.tool);
  const displayKey = tool && runtimeToolDisplayNameKey(tool);
  const label = displayKey ? t(displayKey) : tool?.replace(/^vrcforge_(?:unity_)?/, "").replace(/_/g, " ") || unknown;
  return <div data-unity-write-owner className="space-y-1 font-sans">
    <p>{t("chat.unityWriteOwner.heading")}</p>
    <DataLine label={t("chat.unityWriteOwner.chat")} value={(chatId && (titles?.get(chatId) || chatId)) || value(owner.sessionId) || unknown} />
    <DataLine label={t("chat.unityWriteOwner.turn")} value={value(owner.turnId) ?? unknown} />
    <DataLine label={t("chat.unityWriteOwner.operation")} value={label} />
    <DataLine label={t("chat.unityWriteOwner.since")} value={formatLocalMessageTime(value(owner.startedAt), i18n.resolvedLanguage) || unknown} />
  </div>;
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
  const countSteps = (kind: string) => steps.filter(({ step }) => normalizeAgentStepKind(step.kind || "", step.tool || "") === kind).length;
  const visionStepCount = countSteps("vision");
  const shellStepCount = countSteps("shell");
  const skillStepCount = countSteps("skill");
  const writeStepCount = countSteps("write");
  for (const { step, sourceIndex } of steps) {
    const rawKind = (step.kind || "").toLowerCase();
    const normalizedKind = normalizeAgentStepKind(rawKind, step.tool || "");
    const rowKey = `${normalizedKind}-${sourceIndex}`;
    if ((step.detailRef && !["assistant", "approval", "plan"].includes(normalizedKind))
      || isToolDirectoryInvocation(step.tool || "")) {
      const invocation: TimelineInvocation = {
        id: rowKey, kind: normalizedKind === "shell" ? "command" : normalizedKind === "write" ? "file_edit" : "tool",
        label: step.tool || step.kind || "Tool", status: step.status || "", summary: step.summary || "",
        startedAt: "", completedAt: "", detailRef: step.detailRef,
      };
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
      const stepVisionProvider = step.providerLabel || step.provider || detailedVision?.providerLabel || detailedVision?.provider;
      const stepVisionModel = step.model || detailedVision?.model;
      rows.push(
        <RunRow
          key={rowKey}
          icon="vision"
          title={stepVisionStatus === "analyzed"
              ? t("vision.stepTitle", {
                  model: [stepVisionProvider, stepVisionModel].filter(Boolean).join(" · ") || step.tool || "vision",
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
          {detailedVision?.error ? <ToolFailure kind="vision" diagnostic={[detailedVision.error, detailedVision.reason, step.summary].filter(Boolean).join("\n")} /> : null}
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
              {stepShellResult.stderr ? <OutputBlock label={t("shell.errorOutput")} value={stepShellResult.stderr} danger /> : null}
            </>
          ) : stepResult !== undefined ? <PayloadOutputBlock label={t("skills.data")} value={stepResult} /> : null}
          {step.error || detailedShell?.error ? <ToolFailure kind="shell" diagnostic={[(step.error || detailedShell?.error), step.summary].filter(Boolean).join("\n")} /> : null}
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
          {detailedSkill?.category ? <DataLine label={t("skills.category")} value={detailedSkill.category} /> : null}
          {step.error || detailedSkill?.error ? <ToolFailure kind="skill" diagnostic={[(step.error || detailedSkill?.error), step.summary].filter(Boolean).join("\n")} /> : null}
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
          {step.error || detailedWrite?.error ? <ToolFailure kind="write" diagnostic={[(step.error || detailedWrite?.error), step.summary].filter(Boolean).join("\n")} /> : null}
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
                model: [vision.providerLabel || vision.provider, vision.model].filter(Boolean).join(" · ") || "vision",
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
        {skill.category ? <DataLine label={t("skills.category")} value={skill.category} /> : null}
        {skill.error ? <ToolFailure kind="skill" diagnostic={skill.error} /> : null}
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

export function normalizeAgentSteps(steps: AgentRuntimeResponse["steps"]): OrderedAgentStep[] {
  return (steps || [])
    .map((step, sourceIndex) => ({ step: step as AgentTimelineStep, sourceIndex }))
    .filter(({ step }) => step.historical !== true)
    .sort((left, right) => {
    const leftIndex = typeof left.step.index === "number" ? left.step.index : Number.MAX_SAFE_INTEGER;
    const rightIndex = typeof right.step.index === "number" ? right.step.index : Number.MAX_SAFE_INTEGER;
    if (leftIndex !== rightIndex) {
      return leftIndex - rightIndex;
    }
    return left.sourceIndex - right.sourceIndex;
    });
}

function normalizeAgentStepKind(kind: string, tool = ""): string {
  const normalizedKind = kind.toLowerCase();
  const normalizedTool = tool.toLowerCase();
  if (isStepKindAnswer(kind)) {
    return "assistant";
  }
  if (normalizedKind.includes("reason") || normalizedKind.includes("think")) {
    return "reasoning";
  }
  if (normalizedKind.includes("vision") || normalizedTool.includes("vision")) {
    return "vision";
  }
  if (normalizedKind.includes("approval")) {
    return "approval";
  }
  if (normalizedKind.includes("write")) {
    return "write";
  }
  if (normalizedKind.includes("result")) {
    return "result";
  }
  if (normalizedKind.includes("error")) {
    return "shellError";
  }
  if (normalizedKind.includes("shell") || normalizedTool.includes("shell")) {
    return "shell";
  }
  if (normalizedKind.includes("skill") || normalizedKind.includes("tool")) {
    return "skill";
  }
  if (normalizedKind.includes("plan") || normalizedKind.includes("next")) {
    return "plan";
  }
  return normalizedKind || "unknown";
}

function isStepKindError(kind?: string): boolean {
  const normalized = (kind || "").toLowerCase();
  return normalized.includes("error");
}

function renderPlanReplyRow(
  answer: string,
  planLabel: string,
  questionActions?: ReactNode,
  key = "plan-reply",
) {
  return (
    <div key={key} className="px-1 pt-0.5 text-chat-body text-foreground" data-vrcforge-final-reply>
      <div data-chat-quote-content><ChatMarkdown text={answer} /></div>
      {questionActions}
      {planLabel ? <div className="mt-2 text-2xs leading-relaxed text-muted-foreground/75">{planLabel}</div> : null}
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

export function formatRuntimeModelLine(providerLabel: string | undefined, model: string | undefined): string {
  const provider = providerLabel?.trim();
  const modelName = model?.trim();
  return [provider, modelName].filter(Boolean).join(" · ");
}

export function RunRow({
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
    <div className="min-w-0 text-muted-foreground" style={timelineOrder !== undefined ? { order: timelineOrder } : undefined}>
      <button
        type="button"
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
  scrollable = false,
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
  scrollable?: boolean;
  children?: ReactNode | (() => ReactNode);
  collapsedContent?: ReactNode;
}) {
  const [userOpen, setUserOpen] = useState<boolean | null>(null);
  const open = forceOpen || (controlledOpen ?? userOpen ?? openByDefault);
  return (
    <div className="min-w-0 text-muted-foreground">
      <button
        type="button"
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
          kind === "tool" ? "min-h-8 gap-x-2 py-1" : "min-h-8 flex-wrap gap-x-2 py-1",
          hasMoreResults && "flex-wrap",
        )}
      >
        {processHeader ? (
          <>
            <span className="inline-flex min-w-0 items-center gap-1.5 text-chat-detail">
              <span className="truncate" data-agent-turn-process-title>{title}</span>
              {open ? <ChevronDown className="h-3.5 w-3.5 shrink-0" /> : <ChevronRight className="h-3.5 w-3.5 shrink-0" />}
            </span>
            {showStatus ? <span data-agent-operation-summary-status className={cn("shrink-0 text-xs", statusTone === "danger" ? "text-destructive" : statusTone === "warn" ? "text-warning" : "text-muted-foreground")}>{statusLabel}</span> : null}
          </>
        ) : (
          <>
            {kind === "command" ? <TerminalSquare className="h-3.5 w-3.5 shrink-0" /> : kind === "tool" || kind === "file_edit" ? <Wrench className="h-3.5 w-3.5 shrink-0" /> : <ListChecks className="h-3.5 w-3.5 shrink-0" />}
            <span className="min-w-0 truncate text-chat-detail" data-agent-tool-group-title>{title}</span>
            {summaryMeta ? <span className="shrink-0 text-xs opacity-70">{summaryMeta}</span> : null}
            {hasMoreResults ? <span data-agent-tool-group-pagination className="shrink-0 text-xs opacity-70">{i18n.t("agent.timeline.toolPageHasMore")}</span> : null}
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
            scrollable && "app-scrollbar max-h-[8.5rem] overflow-y-auto overscroll-y-contain pr-1",
          )}
          role={scrollable ? "region" : undefined}
          aria-label={scrollable ? summaryMeta : undefined}
          tabIndex={scrollable ? 0 : undefined}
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

function asAgentShellResult(value: unknown): AgentShellResult | undefined {
  if (!value || typeof value !== "object") {
    return undefined;
  }
  const candidate = value as Partial<AgentShellResult>;
  return typeof candidate.ok === "boolean"
    && typeof candidate.command === "string"
    && typeof candidate.exitCode === "number"
    && typeof candidate.durationSeconds === "number"
    && typeof candidate.stdout === "string"
    && typeof candidate.stderr === "string"
    ? candidate as AgentShellResult
    : undefined;
}

// Keep serialization inside mounted detail components. Folded rows do not need
// a formatted copy of potentially large tool results on every parent render.
function PayloadOutputBlock({ label, value }: { label: string; value: unknown }) {
  return <OutputBlock label={label} value={formatPayload(value)} />;
}

function PayloadDataLine({ label, value }: { label: string; value: unknown }) {
  return <DataLine label={label} value={formatPayload(value)} />;
}

export function formatPayload(value: unknown): string {
  if (value === null || value === undefined) return "-";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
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
