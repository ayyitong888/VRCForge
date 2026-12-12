import { AlertTriangle, Loader2, Pause, Play, X } from "lucide-react";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import type { ChangeGoalStatus, GoalStatus } from "../../features/goals/goal-actions";
import type { AgentGoal, AgentQuestion } from "../../lib/api";
import { dismissNewSessionReminder, isNewSessionReminderDismissed } from "../../lib/app-preferences";
import type { ChatCompactionState } from "../../lib/chat-types";
import { ChatMarkdown } from "./chat-markdown";
import { ChatForkCheckpointNotice } from "./chat-fork-boundary";
import { ActionDialog } from "../ui/action-dialog";
import { Button } from "../ui/button";
import { chatCompactionStatusForDisplay, contextPressureRatio } from "../../lib/chat-compaction-state";
import { providerNoticeText } from "../../lib/chat-timeline-presentation";
import { chatDeepLink } from "../../lib/chat-deep-link";
import type { ReactNode } from "react";
import type { AttentionView } from "./chat-presentation";

function ChatReplyModeBanner({ question, onCancel }: { question?: AgentQuestion; onCancel?: () => void }) {
  const { t } = useTranslation();
  if (!question) return null;
  return <div className="mb-2 flex items-center gap-2 rounded-lg border border-primary/30 bg-primary/5 px-2.5 py-2 text-xs" data-question-reply-mode>
    <span className="min-w-0 flex-1 truncate">{t("questionCard.replyInChat")}: {question.header || question.question || question.questionId}</span>
    <button type="button" className="shrink-0 rounded border border-border px-2 py-1 hover:bg-muted" onClick={onCancel}>{t("common.cancel")}</button>
  </div>;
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

export function ChatAttention({
  view, handoff,
  compaction,
  selectedContextLimit,
  conversationPending,
  handoffSourceChatId,
  onCancelCompaction,
  onRetryCompaction,
  onOpenModelSettings,
  onNewConversationWithHandoff,
  onCancelReply,
  activeGoal,
  onChangeGoalStatus,
  forkCheckpointId,
}: {
  view: AttentionView;
  handoff?: ReactNode;
  compaction?: ChatCompactionState;
  selectedContextLimit?: number;
  conversationPending?: boolean;
  handoffSourceChatId?: string;
  onCancelCompaction?: () => void;
  onRetryCompaction?: () => void;
  onOpenModelSettings?: () => void;
  onNewConversationWithHandoff?: () => void;
  onCancelReply?: () => void;
  activeGoal: AgentGoal | null;
  onChangeGoalStatus: ChangeGoalStatus;
  forkCheckpointId?: string;
}) {
  const { t } = useTranslation();
  const { pendingReplyQuestion, hasHistory, conversation, resourceChatId,
    resourceImageEndpoint, resourceProjectPath, runtimeRuns, readOnlyHistory } = view;
  const [goalActionBusy, setGoalActionBusy] = useState(false);
  const [goalActionError, setGoalActionError] = useState("");
  async function setActiveGoalStatus(status: GoalStatus) {
    if (!activeGoal || goalActionBusy) return;
    setGoalActionBusy(true);
    setGoalActionError("");
    try {
      await onChangeGoalStatus(activeGoal, status);
    } catch {
      setGoalActionError(t("goal.updateFailed"));
    } finally {
      setGoalActionBusy(false);
    }
  }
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
  const pressureRatio = contextPressureRatio(visibleCompaction, selectedContextLimit);
  const showNewSessionReminder = pressureRatio === undefined && hasHistory && !conversationPending && !readOnlyHistory
    && visibleCompaction?.status === "applied"
    && (typeof visibleCompaction.afterTokens === "number" && Number.isFinite(visibleCompaction.afterTokens)
      && typeof visibleCompaction.contextLimit === "number" && Number.isFinite(visibleCompaction.contextLimit)
      && visibleCompaction.contextLimit > 0
      && (selectedContextLimit === undefined || selectedContextLimit <= visibleCompaction.contextLimit)
      && visibleCompaction.afterTokens > visibleCompaction.contextLimit / 2);
  return (
    <>
      {showNewSessionReminder && resourceChatId && visibleCompaction.generation ? (
        <NewSessionReminder key={`${resourceChatId}\n${visibleCompaction.generation}`} chatId={resourceChatId}
          generation={visibleCompaction.generation} />
      ) : null}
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
      <ChatReplyModeBanner question={pendingReplyQuestion} onCancel={onCancelReply} />
      <CompactionStatus state={pressureRatio !== undefined && visibleCompaction?.status === "suppressed" ? undefined : visibleCompaction} onCancel={onCancelCompaction} onRetry={onRetryCompaction} />
      {hasHistory && handoff ? <div className="mb-2">{handoff}</div> : null}
      <ChatForkCheckpointNotice endpoint={resourceImageEndpoint} projectPath={resourceProjectPath}
        checkpointId={forkCheckpointId} runtimeRuns={runtimeRuns} />
      {activeGoalBar}
    </>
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
  const detail = state.status === "failed" || state.status === "suppressed"
    ? providerNoticeText(state.providerError, t) : "";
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
      <span className="min-w-0 flex-1 whitespace-pre-wrap break-words">{detail ? label + "\n" + detail : label}</span>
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
