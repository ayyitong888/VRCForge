import { useEffect, useMemo, useState } from "react";
import { ChevronRight, Code2, Loader2, RefreshCw } from "lucide-react";
import type { TFunction } from "i18next";
import { useTranslation } from "react-i18next";
import { fetchSubAgent, type AgentRuntimeResponse, type SubAgentTask } from "../../lib/api";
import { belongsToChildTurn, readChildTimeline, type TurnTimeline } from "../../features/subagents/child-timeline";
import { ApiError } from "../../lib/api/http";
import type { ConversationItem } from "../../lib/chat-types";
import { normalizeAgentRuntimePhase, normalizeRuntimePauseStatus } from "../../lib/chat-streaming";
import { projectConversationSteeringMessages } from "../../lib/chat-steering-projection";
import { isFinalAssistantTimelineEvent, materializeRuntimeTimeline, mergeConversationTimelineItems, mergeRuntimeTimelines, projectRuntimeResponseForDisplay, runtimeTerminalStatusKey, subAgentLifecycleItems } from "../../lib/chat-timeline-presentation";
import { conversationRoundDateSeparators } from "../../lib/message-time";
import { displaySubAgentStatus, hasIncompleteChildReport, subAgentTaskIssueText } from "../../lib/subagent-ui";
import { subAgentResultSummaryText } from "../../lib/subagent-merge";
import { copyableAgentDialogueText, formatPayload } from "../../lib/conversation-utils";
import { ConversationCard, MessageDateSeparator } from "../chat/conversation-card";
import type { ChatResourceImageScope } from "../../features/chat/media/load-chat-resource-image";
import { WorkSegmentRow } from "../chat/conversation-timeline";
import { Button } from "../ui/button";
import { OutputBlock } from "../ui/output-block";
import { OutfitInspectionEvidence, subAgentInspectionConclusion, subAgentInspectionResult } from "./sub-agent-inspection-report";

export type SubAgentTimelineCache = Map<string, TurnTimeline>;
type ReadTurnDialogue = { model: string; copyItem?: ConversationItem };
const RUNNING = new Set(["queued", "running", "cancelling"]);
const BUDGET_STOP = "model_turn_budget_exhausted";
const PAUSED_EVIDENCE_HEADING = "Tool evidence excerpts (quoted tool data):";

const LEGACY_BUDGET_SUFFIX = /\s*（已暂停：达到本轮显式配置的 \d+ 次模型轮次上限，任务尚未完成。已有进展和会话记录已保留；可在当前聊天发送“继续”接着处理。）\s*$/;

function childPauseStatusText(value: unknown): string {
  if (typeof value !== "string") return "";
  const text = value.split(PAUSED_EVIDENCE_HEADING, 1)[0].replace(LEGACY_BUDGET_SUFFIX, "").trim();
  if (/^Runtime paused before the next (action|model request); the task is not complete\.$/i.test(text)) return "";
  if (text.startsWith("{") || text.startsWith("[")) {
    try {
      const parsed = JSON.parse(text);
      if (parsed && typeof parsed === "object") return "";
    } catch {
      // Ordinary text may start with a bracket.
    }
  }
  return text;
}

function recordedResponse(turn: SubAgentTask): AgentRuntimeResponse | undefined {
  const result = turn.result?.rawResult as Partial<AgentRuntimeResponse> | undefined;
  if (result && turn.childSessionId && (result.sessionId || result.session_id) === turn.childSessionId
    && belongsToChildTurn(result.clientTurnId, turn.id) && (result.turnId || result.turn_id) && result.plan) {
    return result as AgentRuntimeResponse;
  }
}

export function subAgentConversationModel(turn: SubAgentTask): string {
  return recordedResponse(turn)?.model?.trim() || turn.reportedModel?.trim() || "";
}

function childTaskInput(turn: SubAgentTask): Extract<ConversationItem, { type: "user" | "system_trigger" }> {
  const input = { id: `user-${turn.id}`, clientTurnId: turn.id, text: turn.task, createdAt: turn.createdAt };
  return turn.taskSource === "user" ? { ...input, type: "user" } : { ...input, type: "system_trigger", source: "subagent" };
}

function turnItems(turn: SubAgentTask, timeline?: TurnTimeline): ConversationItem[] {
  const input = childTaskInput(turn);
  const recorded = recordedResponse(turn);
  const ledger = timeline?.run;
  const startedAt = recorded?.startedAt || ledger?.startedAt || turn.startedAt;
  const events = mergeRuntimeTimelines(
    recorded ? materializeRuntimeTimeline(recorded, startedAt || turn.createdAt || "") : [],
    timeline?.events || [],
  );
  if (RUNNING.has(turn.status)) {
    const phase = [...events].reverse().find(event => event.kind === "phase");
    return [input, {
      id: turn.id, type: "streaming", clientTurnId: turn.id, sessionId: turn.childSessionId,
      turnId: ledger?.turnId, createdAt: startedAt || turn.createdAt, timeline: events, text: "",
      phase: normalizeAgentRuntimePhase(phase?.payload.phase || phase?.payload.status),
      stopRequested: turn.status === "cancelling" || turn.cancelRequested === true,
    }];
  }
  const completedAt = recorded?.completedAt || turn.stoppedAt;
  const legacyBudgetReply = recorded?.plan.nextStep === "paused" && recorded.plan.reason === BUDGET_STOP
    && !normalizeRuntimePauseStatus(recorded.plan.pauseStatus) && recorded.plan.reply === turn.result?.finalReport
    ? recorded.plan.reply : undefined;
  const responseTimeline = events.map(event => {
    if (!isFinalAssistantTimelineEvent(event) || event.payload.authorRole || event.payload.messageId) return event;
    if (event.id === `${turn.id}:paused-report` && turn.status === "paused") {
      return { ...event, payload: { ...event.payload, authorRole: "runtime" as const } };
    }
    // This legacy budget path appended a host suffix to the stored model reply.
    // Use the matching owned raw reply and report to remove only that suffix.
    if (legacyBudgetReply && event.payload.summary === legacyBudgetReply) {
      return { ...event, payload: { ...event.payload, summary: legacyBudgetReply.replace(LEGACY_BUDGET_SUFFIX, "") } };
    }
    return event;
  });
  const elapsed = (Date.parse(completedAt || "") - Date.parse(startedAt || "")) / 1000;
  const response: AgentRuntimeResponse = {
    ok: turn.status === "completed",
    sessionId: turn.childSessionId || "", session_id: turn.childSessionId || "",
    turnId: ledger?.turnId || "", turn_id: ledger?.turnId || "",
    clientTurnId: turn.id,
    observe: {},
    ...recorded,
    plan: { summary: "", planner: "", shellNeeded: false, ...recorded?.plan },
    startedAt, completedAt, timeline: responseTimeline,
    status: turn.status === "cancelled" || turn.status === "interrupted" ? turn.status : recorded?.status || ledger?.status,
  };
  return [input, {
    id: turn.id, type: "agent", response,
    createdAt: startedAt, completedAt, elapsedSeconds: Number.isFinite(elapsed) && elapsed >= 0 ? elapsed : undefined,
  }];
}

function withRecordedResult(turn: SubAgentTask, stored?: SubAgentTask): SubAgentTask {
  if (turn.result || stored?.id !== turn.id || stored.childSessionId !== turn.childSessionId || !stored.result) return turn;
  return { ...turn, result: stored.result };
}

function taskSourceLabel(turn: SubAgentTask, t: TFunction): string | undefined {
  if (turn.taskSource === "parent_agent") return t("subagent.parentTaskSource");
  if (turn.taskSource === "retry") return t("subagent.retryTaskSource");
  if (turn.taskSource === "user") return undefined;
  if (turn.retryOf) return t("subagent.retryTaskSource");
  if (turn.parentChatId && turn.parentSessionId && turn.parentTurnId && turn.parentClientTurnId) {
    return t("subagent.parentTaskSource");
  }
  return t("agent.subagentTask");
}

export function subAgentConversationCopyItem(
  turn: SubAgentTask, t: TFunction, timeline?: TurnTimeline,
): ConversationItem | undefined {
  const item = turnItems(turn, timeline)[1];
  if (item.type !== "agent") return;
  const response = projectRuntimeResponseForDisplay(item.response, t);
  if (copyableAgentDialogueText(response)) return { ...item, response };
}

function legacySubAgentResult(turn: SubAgentTask, t: TFunction): string {
  if (turn.status === "failed") return childPauseStatusText(turn.result?.finalReport);
  if (turn.status !== "completed") return "";
  return subAgentInspectionConclusion(turn, t) || childPauseStatusText(subAgentResultSummaryText(turn))
    || (turn.result?.schema === "vrcforge.sub_agent.skill_delegate.v1" ? "" : childPauseStatusText(turn.result?.finalReport));
}

function privateChildMessage(turn: SubAgentTask, notice?: AgentRuntimeResponse["plan"]["businessStatus"]) {
  if (notice?.code === "native_incomplete_reply_limit") return notice.message;
  if (!notice && hasIncompleteChildReport(turn)) return turn.error || turn.summary;
}

function TurnTechnicalDetails({ turn, readError }: { turn: SubAgentTask; readError?: string }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const panelId = `subagent-technical-${turn.id}`;
  const raw = open ? recordedResponse(turn) : undefined;
  const notice = raw?.plan.businessStatus;
  const projected = raw && notice ? projectRuntimeResponseForDisplay(raw, t).plan.businessStatus : undefined;
  // A child receipt may repeat the same private message in its error, report and event history.
  const privateText = privateChildMessage(turn, notice);
  const technicalText = (value: unknown) => projected || privateText ? JSON.stringify(value, (_key, field) =>
    field === notice ? projected : privateText && field === privateText ? projected?.message : field, 2) : formatPayload(value);
  return (
    <div className="px-1">
      <Button type="button" variant="ghost" size="xs" className="text-muted-foreground"
        aria-expanded={open} aria-controls={panelId} onClick={() => setOpen((value) => !value)} data-subagent-technical-details>
        <ChevronRight className={`h-3.5 w-3.5 ${open ? "rotate-90" : ""}`} aria-hidden="true" />
        <Code2 className="h-3.5 w-3.5" aria-hidden="true" />
        {t("subagent.technicalDetails")}
      </Button>
      <div id={panelId} hidden={!open} className="mt-1.5 space-y-2">
        {open && (turn.error || turn.errorCode || readError) ? <OutputBlock label={t("subagent.errorDetails")}
          value={[turn.errorCode, privateText && turn.error === privateText ? projected?.message : turn.error, readError].filter(Boolean).join("\n")} /> : null}
        {open && turn.result ? <OutputBlock label={t("subagent.result")} value={technicalText(turn.result)} /> : null}
        {open && turn.events?.length ? <OutputBlock label={t("subagent.eventHistory")} value={technicalText(turn.events)} /> : null}
        {open && turn.parentContinuationStatus ? <div className="text-xs text-muted-foreground">
          {t("subagent.parentContinuation")}: {turn.parentContinuationStatus}
        </div> : null}
      </div>
    </div>
  );
}

/** Read the child's existing public ledger; opening a conversation never starts a turn. */
export function SubAgentConversation({ endpoint, turns, childTasks = [], developerOptionsEnabled = false, onCopyItem, onOpenChatById,
  onOpenSubAgent, chatResourceImageContext, selectedTaskId, onTurnRead, timelineCache }: {
  endpoint: string;
  turns: SubAgentTask[];
  childTasks?: SubAgentTask[];
  chatResourceImageContext?: Pick<ChatResourceImageScope, "endpoint" | "chatId" | "projectPath">;
  developerOptionsEnabled?: boolean;
  onCopyItem?: (item: ConversationItem) => Promise<boolean>;
  onOpenChatById?: (chatId: string) => void;
  onOpenSubAgent?: (taskId: string) => void;
  selectedTaskId?: string;
  onTurnRead?: (taskId: string, dialogue: ReadTurnDialogue) => void;
  timelineCache?: SubAgentTimelineCache;
}) {
  const { t } = useTranslation();
  const [timelines, setTimelines] = useState<Record<string, TurnTimeline>>({});
  const [readError, setReadError] = useState<{ turnId: string; message: string } | null>(null);
  const [localCache] = useState<SubAgentTimelineCache>(() => new Map());
  const cache = timelineCache ?? localCache;
  const [refresh, setRefresh] = useState(0);
  const sessionId = turns[0]?.childSessionId || "";
  const turnKey = turns.map((turn) => `${turn.id}:${turn.status}:${turn.resultAvailable}`).join("|");
  const polling = turns.some((turn) => RUNNING.has(turn.status));

  useEffect(() => {
    if (!endpoint || (!sessionId && !turns.some(turn => turn.resultAvailable))) return;
    const controller = new AbortController();
    const loaded: Record<string, TurnTimeline> = {};
    const completedReads = new Set<string>();
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function read() {
      try {
        const pendingTurns = turns.filter((turn) => !completedReads.has(turn.id) || RUNNING.has(turn.status));
        const reads = await Promise.allSettled(pendingTurns.map(async (turn) => {
          const current: TurnTimeline = { ...(loaded[turn.id] || cache.get(turn.id) || { events: [], nextSequence: 0 }) };
          // List snapshots can omit a prior turn's result. Its detail owns
          // the persisted command output behind the public timeline rows.
          async function readDetail() {
            const key = `${turn.status}:${turn.resultAvailable}`;
            if (current.detailChecked === key || RUNNING.has(turn.status) || turn.result) return;
            try {
              current.detail = (await fetchSubAgent(endpoint, turn.id, controller.signal)).task;
            } catch (cause) {
              if (turn.resultAvailable || !(cause instanceof ApiError) || cause.status !== 404) throw cause;
            }
            current.detailChecked = key;
          }
          const outcomes = await Promise.allSettled([
            readChildTimeline(endpoint, sessionId, turn.id, controller.signal, current), readDetail(),
          ]);
          if (controller.signal.aborted) return;
          loaded[turn.id] = current;
          cache.set(turn.id, current);
          const failed = outcomes.find(result => result.status === "rejected");
          if (failed) throw failed.reason;
          completedReads.add(turn.id);
        }));
        if (!controller.signal.aborted) {
          const failedIndex = reads.findIndex(result => result.status === "rejected");
          const failed = reads[failedIndex];
          setTimelines({ ...loaded });
          setReadError(failed?.status === "rejected" ? {
            turnId: pendingTurns[failedIndex].id,
            message: failed.reason instanceof Error ? failed.reason.message : String(failed.reason),
          } : null);
        }
      } finally {
        if (!controller.signal.aborted) {
          if (polling) timer = setTimeout(() => void read(), 1500);
        }
      }
    }
    void read();
    return () => { controller.abort(); if (timer !== undefined) clearTimeout(timer); };
    // Poll cursors belong to this child and these turn identities, not list-object refreshes.
  }, [endpoint, sessionId, turnKey, refresh, polling, cache]);

  const timelineFor = (id: string) => timelines[id] || cache.get(id);
  const turnsWithResults = turns.map(turn => withRecordedResult(turn, timelineFor(turn.id)?.detail));
  const selectedTurn = turns.find(turn => turn.id === selectedTaskId);
  const selectedTimeline = selectedTurn && timelineFor(selectedTurn.id);
  const dialogue = useMemo(() => {
    if (!selectedTurn) return undefined;
    const turn = withRecordedResult(selectedTurn, selectedTimeline?.detail);
    const run = selectedTimeline?.run;
    const ledgerModel = run && turn.childSessionId && run.sessionId === turn.childSessionId && belongsToChildTurn(run.clientTurnId, turn.id)
      ? run.model?.trim() : "";
    return {
      model: subAgentConversationModel(turn) || ledgerModel || "",
      copyItem: subAgentConversationCopyItem(turn, t, selectedTimeline),
    };
  }, [selectedTurn, selectedTimeline, t]);
  useEffect(() => {
    if (selectedTaskId && dialogue) onTurnRead?.(selectedTaskId, dialogue);
  }, [selectedTaskId, dialogue, onTurnRead]);
  const scopedChildTasks = useMemo(() => (sessionId ? childTasks.filter((task) => task.parentSessionId === sessionId) : []), [childTasks, sessionId]);
  const childThreads = useMemo(() => new Map(scopedChildTasks.map((task) => [task.id, task.childSessionId || task.id])), [scopedChildTasks]);
  const childLifecycleItems = useMemo(() => scopedChildTasks.flatMap((task) => {
    const items = subAgentLifecycleItems(task, t("agent.subagentTask"));
    return items.map((entry) => {
      const ownerTurn = turnsWithResults.find((candidate) => belongsToChildTurn(entry.event.clientTurnId, candidate.id))
        ?? (turnsWithResults.length === 1 ? turnsWithResults[0] : undefined);
      if (!ownerTurn) return entry;
      const targetClientTurnId = recordedResponse(ownerTurn)?.clientTurnId || ownerTurn.id;
      return { ...entry, event: { ...entry.event, clientTurnId: targetClientTurnId, turnId: undefined } };
    });
  }), [scopedChildTasks, turnsWithResults, t]);
  const projection = projectConversationSteeringMessages(mergeConversationTimelineItems(
    turnsWithResults.flatMap(turn => turnItems(turn, timelineFor(turn.id))),
    childLifecycleItems,
  ));
  const loading = Boolean(endpoint && sessionId && !readError && turns.some(turn => !timelineFor(turn.id)));
  const hasContent = turnsWithResults.some(turn => turn.task?.trim() || turn.summary?.trim() || turn.result || timelineFor(turn.id)?.events.length);
  const dateSeparators = conversationRoundDateSeparators(projection.items, projection.initialUsersByTurnId);
  return (
    <div className="space-y-6" data-vrcforge-subagent-conversation data-subagent-session={sessionId}>
      {projection.items.map(item => {
        if (item.type !== "agent" && item.type !== "streaming") return null;
        const turn = turnsWithResults.find(task => task.id === item.id);
        if (!turn) return null;
        const input = projection.initialUsersByTurnId.get(item.id) || childTaskInput(turn);
        const response = item.type === "agent" ? item.response : undefined;
        const historicalInspection = response ? subAgentInspectionResult(turn) : null;
        const typedBudgetPause = normalizeRuntimePauseStatus(response?.plan.pauseStatus);
        const budgetStop = Boolean(typedBudgetPause) || turn.reason === BUDGET_STOP || response?.plan.reason === BUDGET_STOP;
        const hasTerminalStatus = runtimeTerminalStatusKey(response?.plan.plannerFailure?.code)
          || response?.plan.businessStatus || response?.plan.hardError;
        const modelWords = response ? copyableAgentDialogueText(response) : "";
        const errorText = turn.resultUnavailable || (
          !hasTerminalStatus && !historicalInspection && !budgetStop && turn.status !== "paused" && turn.status !== "cancelled" && turn.status !== "interrupted"
        ) ? subAgentTaskIssueText(turn) : "";
        const turnReadError = readError?.turnId === turn.id ? readError.message : undefined;
        const paused = Boolean(response && (turn.status === "paused" || budgetStop));
        const legacyResult = response && !paused && !hasTerminalStatus && !modelWords ? legacySubAgentResult(turn, t) : "";
        const hasContent = modelWords || hasTerminalStatus || legacyResult || historicalInspection
          || response?.steps?.length || response?.timeline?.length;
        const empty = item.type === "agent" && !hasContent && !errorText && !budgetStop
          && !paused && !loading && !turnReadError && turn.status !== "cancelled" && turn.status !== "interrupted";
        const pauseNotice = response?.plan.businessStatus;
        const incomplete = pauseNotice?.code === "native_incomplete_reply_limit";
        const privateText = privateChildMessage(turn, pauseNotice);
        const pauseText = (value: unknown) => value === privateText ? "" : childPauseStatusText(value);
        const pauseSummary = paused ? pauseText(turn.result?.summaryText) || pauseText(turn.result?.finalReport)
          || pauseText(turn.summary) : "";
        const remaining = paused ? pauseText(turn.result?.remainingTask) : "";
        const canResume = turn.canResume ?? typedBudgetPause?.canResume ?? turn.result?.resumable === true;
        const pauseDetails = paused ? (
          <div data-subagent-paused-report className="space-y-1">
            {pauseSummary && !modelWords.includes(pauseSummary) ? <p className="whitespace-pre-line">{pauseSummary}</p> : null}
            {remaining && !pauseSummary.includes(remaining) ? <p>{remaining}</p> : null}
            {canResume ? <p>{t("subagent.resumeQuestionHint")}</p> : null}
          </div>
        ) : undefined;
        const supplement = response ? (
          <>
            {paused && !typedBudgetPause ? (
              <div role="status" className="space-y-1 px-1 text-xs text-muted-foreground">
                {!incomplete && <p>{budgetStop ? t("subagent.budgetPaused") : subAgentTaskIssueText(turn) || displaySubAgentStatus(turn.status)}</p>}
                {pauseDetails}
              </div>
            ) : null}
            {errorText ? <p role="status" className="break-words px-1 text-chat-body text-destructive">{errorText}</p> : null}
            {legacyResult ? <p role="status" data-subagent-result-status className="break-words whitespace-pre-line px-1 text-sm text-muted-foreground">{legacyResult}</p> : null}
            {empty ? <p className="px-1 text-xs text-muted-foreground">{t("subagent.noConversation")}</p> : null}
          </>
        ) : undefined;
        return (
          <section key={turn.id} data-subagent-conversation-turn={turn.id}>
            {dateSeparators.has(item) ? <MessageDateSeparator timestamp={dateSeparators.get(item)} /> : null}
            <ConversationCard item={item} onCopyItem={onCopyItem} onOpenChatById={onOpenChatById} onOpenSubAgent={onOpenSubAgent}
              childThreads={childThreads.size ? childThreads : undefined}
              agentReplySupplement={supplement}
              agentPauseSupplement={typedBudgetPause ? pauseDetails : undefined}
              agentProcessSupplement={historicalInspection ? (
                <div data-subagent-inspection-activity>
                  <WorkSegmentRow kind="tool" activity="inspect" title={t("subagent.inspection.scanActivity")} statusLabel="" statusTone="muted">
                    <OutfitInspectionEvidence inspection={historicalInspection} />
                  </WorkSegmentRow>
                </div>
              ) : undefined}
              streamingStatus={item.type === "streaming" ? {} : undefined}
              compactAgentReply={turns.length <= 1} developerOptionsEnabled={developerOptionsEnabled}
              chatResourceImageContext={chatResourceImageContext}
              initialUserContent={<div data-subagent-user-message data-subagent-task-source={input.type === "user" ? "user" : "subagent"}>
                <ConversationCard item={input} userMessageAuthor={taskSourceLabel(turn, t)} onCopyItem={onCopyItem} />
              </div>} />
            {developerOptionsEnabled && (turn.result || turn.events?.length || turn.parentContinuationStatus || turn.error || turn.errorCode || turnReadError)
              ? <TurnTechnicalDetails turn={turn} readError={turnReadError} /> : null}
          </section>
        );
      })}
      {(loading && !hasContent) || (readError && polling) ? (
        <div role="status" className="flex items-center gap-2 text-xs text-muted-foreground">
          {!hasContent && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}{t(readError && polling ? "header.reconnecting" : "common.loading")}
        </div>
      ) : null}
      {readError && !polling && !loading ? <div role="alert" className="text-xs text-muted-foreground">
        <p>{t("subagent.conversationLoadFailed")}</p>
        <Button variant="ghost" size="xs" className="mt-1" onClick={() => setRefresh((value) => value + 1)}><RefreshCw className="h-3.5 w-3.5" />{t("common.refresh")}</Button>
      </div> : null}
    </div>
  );
}
