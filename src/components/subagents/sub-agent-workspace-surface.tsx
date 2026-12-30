import type { AnswerFromCard } from "../../features/chat/turns/answer-question";
import { chatModelName } from "../../lib/chat-model-name";
import { Ban, Check, Loader2, ArrowLeft, ArrowUp, X } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { useTranslation } from "react-i18next";
import { fetchAgentQuestions, type AgentQuestion, type SubAgentRole, type SubAgentTask } from "../../lib/api";
import { filterQuestionsForRuntimeScope } from "../../lib/runtime-scope";
import { elapsedSecondsSince } from "../../lib/chat-streaming";
import type { ConversationItem } from "../../lib/chat-types";
import { canAdoptSubAgentResult, canCancelSubAgentTask, canDismissSubAgentResult, canResumeSubAgentTask } from "../../lib/subagent-merge";
import { displaySubAgentStatus, formatUnifiedDuration, isActiveSubAgentStatus, subAgentLocalizedName, subAgentModelDisplay, subAgentRoleLabel, subAgentStatusTone } from "../../lib/subagent-ui";
import { latestSubAgentTask } from "../../lib/subagent-state";
import { groupSubAgentThreads } from "../../lib/subagent-threads";
import { Badge } from "../ui/badge";
import { MessageCopyButton } from "../chat/message-copy-button";
import { AgentQuestionCard } from "../chat/agent-question-card";
import { Button } from "../ui/button";
import { SubAgentConversation, subAgentConversationModel, type SubAgentTimelineCache } from "./sub-agent-conversation";
import { subAgentInspectionConclusion } from "./sub-agent-inspection-report";
import { SubAgentMark } from "./sub-agent-panel";
import { useConversationScroll } from "../../hooks/use-conversation-scroll";
import { capturePreviewsForQuestion } from "../../features/chat/questions/capture-previews";

export function SubAgentWorkspaceSurface({ tasks, roles, selected, endpoint = "", developerOptionsEnabled = false,
  onSelect, onCancel, onRetry, onResume, onMerge, busyTaskIds, onClose, onCloseSidebar, onCopyItem, onOpenChatById, emptyMessage, timelineCache,
  questions = [], onLoadQuestion, onAnswerQuestion, onDismissQuestion, onStopQuestionContinuation,
}: {
  tasks: SubAgentTask[];
  roles?: SubAgentRole[];
  selected: SubAgentTask | null;
  emptyMessage?: string;
  timelineCache?: SubAgentTimelineCache;
  endpoint?: string;
  developerOptionsEnabled?: boolean;
  onSelect?: (taskId: string) => void;
  onRetry: (taskId: string) => void;
  onCancel: (taskId: string) => void;
  onResume: (taskId: string, question: string) => Promise<boolean>;
  onMerge: (task: SubAgentTask, decision: "adopted" | "dismissed") => void;
  busyTaskIds: ReadonlySet<string>;
  onClose: () => void;
  onCloseSidebar?: () => void;
  onCopyItem?: (item: ConversationItem) => Promise<boolean>;
  onOpenChatById?: (chatId: string) => void;
  questions?: AgentQuestion[];
  onLoadQuestion?: (question: AgentQuestion, allowOutOfScope: boolean) => void;
  onAnswerQuestion?: AnswerFromCard;
  onDismissQuestion?: (questionId: string) => void;
  onStopQuestionContinuation?: (question: AgentQuestion) => void | Promise<void>;
}) {
  const { t } = useTranslation();
  const [resumeQuestion, setResumeQuestion] = useState("");
  const [resumeSubmitting, setResumeSubmitting] = useState(false);
  const [readTurn, setReadTurn] = useState<{ taskId: string; endpoint: string; model: string; copyItem?: ConversationItem }>();
  const recordReadTurn = useCallback((taskId: string, dialogue: { model: string; copyItem?: ConversationItem }) => {
    setReadTurn({ taskId, endpoint, ...dialogue });
  }, [endpoint]);
  const threads = useMemo(() => groupSubAgentThreads(tasks), [tasks]);
  const activeThread = threads.find((thread) => thread.turns.some((turn) => turn.id === selected?.id));
  const activeTask = activeThread ? latestSubAgentTask(selected, activeThread.task) : null;
  const parentThread = activeTask?.parentSessionId
    ? threads.find((thread) => thread.id !== activeThread?.id && thread.turns.some((turn) => turn.childSessionId === activeTask.parentSessionId))
    : undefined;
  const childSessionId = activeTask?.childSessionId || "";
  const projectRoot = activeTask?.projectPath || "";
  const chatResourceImageContext = activeTask?.parentChatId && projectRoot ? {
    endpoint,
    chatId: activeTask.parentChatId,
    projectPath: projectRoot,
  } : undefined;
  const waitingForQuestion = activeTask?.status === "waiting_for_continuation";
  const childQuestions = activeTask?.status === "cancelled" ? []
    : filterQuestionsForRuntimeScope(questions, { sessionId: childSessionId, projectRoot });
  useEffect(() => {
    if (!waitingForQuestion || !endpoint || !childSessionId || !onLoadQuestion) return;
    let current = true;
    void fetchAgentQuestions(endpoint, { sessionId: childSessionId, projectRoot, activeOnly: true }).then(({ questions }) => {
      if (current) {
        for (const question of filterQuestionsForRuntimeScope(questions, { sessionId: childSessionId, projectRoot })) {
          onLoadQuestion(question, true);
        }
      }
    }).catch(() => { /* Runtime question events can still deliver the pending card. */ });
    return () => { current = false; };
  }, [childSessionId, projectRoot, endpoint, waitingForQuestion, onLoadQuestion]);
  const currentRead = readTurn?.taskId === activeTask?.id && readTurn?.endpoint === endpoint ? readTurn : undefined;
  const activeModel = activeTask && (subAgentConversationModel(activeTask) || currentRead?.model);
  const modelDisplay = activeTask ? subAgentModelDisplay(activeTask, currentRead?.model) : undefined;
  const roleLabel = activeTask?.role ? subAgentRoleLabel(activeTask.role, roles) : "";
  const localExecution = activeTask?.handler && activeTask.handler !== "llm_readonly" && activeTask.handler !== "llm_worker" && !activeTask.childSessionId;
  const executionLabel = chatModelName(activeModel, modelDisplay?.assignedProvider) || t(localExecution ? "subagent.modelNotUsed"
    : activeTask && isActiveSubAgentStatus(activeTask.status) ? "subagent.modelPending" : "subagent.modelNotRecorded");
  const showAssignedModel = Boolean(modelDisplay?.hasExplicitRoute && modelDisplay.assignedLabel
    && modelDisplay.assignedLabel.trim().toLowerCase() !== executionLabel.trim().toLowerCase());
  const activeDisplayName = activeTask ? subAgentLocalizedName(activeTask, roles) : t("subagent.conversation");
  const isExecutionWorker = activeTask?.handler === "llm_worker" || activeTask?.role === "llm_worker";
  const end = Date.parse(activeTask?.stoppedAt || "");
  const elapsed = activeTask && !activeTask.childSessionId && !subAgentInspectionConclusion(activeTask, t) && Number.isFinite(end)
    ? elapsedSecondsSince(activeTask.startedAt, end) : undefined;
  const copyItem = currentRead?.copyItem;
  const conversationEndRef = useRef<HTMLDivElement>(null);
  const { onScroll, beginReading } = useConversationScroll({ chatKey: activeThread?.id || "", endRef: conversationEndRef });
  const canCancel = activeTask ? canCancelSubAgentTask(activeTask) : false;
  const canRetry = activeTask?.status === "failed" && !activeTask.mergeDecision;
  const canResume = activeTask ? canResumeSubAgentTask(activeTask) : false;
  const canAdopt = activeTask ? canAdoptSubAgentResult(activeTask) : false;
  const canDismiss = activeTask ? canDismissSubAgentResult(activeTask) : false;
  const actionBusy = activeTask ? busyTaskIds.has(activeTask.id) : false;

  useEffect(() => setResumeQuestion(""), [activeTask?.id]);
  async function submitResume(event?: FormEvent<HTMLFormElement>) {
    event?.preventDefault();
    const question = resumeQuestion.trim();
    if (!activeTask || !canResume || !question || actionBusy || resumeSubmitting) return;
    setResumeSubmitting(true);
    try { if (await onResume(activeTask.id, question)) setResumeQuestion(""); }
    finally { setResumeSubmitting(false); }
  }

  return (
    <section className="flex h-full min-h-0 flex-col overflow-hidden bg-transparent" data-vrcforge-subagent-workspace-surface>
      <header className="shrink-0 border-b border-border px-3 py-2">
        <div className="flex items-center gap-2">
      <Button type="button" variant="ghost" size="icon-sm" className="shrink-0 p-0" onClick={() => parentThread && onSelect ? onSelect(parentThread.task.id) : onClose()}
            data-app-tooltip={t("subagent.backToList")} aria-label={t("subagent.backToList")} data-vrcforge-subagent-back>
            <ArrowLeft className="h-3.5 w-3.5" />
          </Button>
          {activeThread ? <SubAgentMark threadId={activeThread.id} /> : null}
          <span className="min-w-0 flex-1 truncate text-sm font-medium">{activeDisplayName}</span>
          {elapsed !== undefined ? <span className="shrink-0 text-xs tabular-nums text-muted-foreground" data-subagent-duration>
            {t("agent.elapsed", { time: formatUnifiedDuration(elapsed) })}
          </span> : null}
          {activeTask ? <Badge tone={subAgentStatusTone(activeTask.status)}>{displaySubAgentStatus(activeTask.status)}</Badge> : null}
          {copyItem && onCopyItem ? <MessageCopyButton key={copyItem.id} onCopy={() => onCopyItem(copyItem)} data-subagent-copy-reply /> : null}
          {onCloseSidebar ? <Button type="button" variant="ghost" size="icon-sm" className="shrink-0 p-0" onClick={onCloseSidebar}
            aria-label={t("common.close")} data-app-tooltip={t("common.close")} data-vrcforge-close-subagent-sidebar>
            <X className="h-3.5 w-3.5" />
          </Button> : null}
        </div>
        {activeTask ? <div className="flex flex-wrap items-center gap-x-3 gap-y-1 pl-9 text-xs text-muted-foreground">
          {roleLabel ? (
            <Badge tone="muted" className="h-5 px-1.5 text-2xs font-normal" data-subagent-role={activeTask.role}>
              {roleLabel}
            </Badge>
          ) : null}
          {showAssignedModel ? (
            <span className="min-w-0 [overflow-wrap:anywhere]" data-subagent-assigned-model>
              {t("subagent.assignedModelValue", { model: modelDisplay!.assignedLabel })}
            </span>
          ) : null}
          <span className="min-w-0 [overflow-wrap:anywhere]" data-subagent-model>
            {t("subagent.modelValue", { model: executionLabel })}
          </span>
          {modelDisplay?.modelDiffers && modelDisplay.reportedModel ? (
            <span className="min-w-0 [overflow-wrap:anywhere]" data-subagent-reported-model>
              {t("subagent.reportedModelValue", { model: chatModelName(modelDisplay.reportedModel, modelDisplay.assignedProvider) })}
            </span>
          ) : null}
          {localExecution && activeTask.parentModel ? <span className="min-w-0 [overflow-wrap:anywhere]" data-subagent-parent-model>
            {t("subagent.parentModelValue", { model: activeTask.parentModel })}
          </span> : null}
        </div> : null}
      </header>

      {activeTask && activeThread ? <section className="flex min-h-0 flex-1 flex-col overflow-hidden">
        {activeTask.mergeDecision ? <div className="flex items-center gap-2 px-5 py-2 text-xs">
          <Badge tone="muted">{t(activeTask.mergeDecision === "adopted" ? "subagent.mergedBadge" : "subagent.dismissedBadge")}</Badge>
        </div> : null}
        <div
          className="app-scrollbar min-h-0 flex-1 overflow-auto pl-7 pr-4 py-5 md:pl-8 md:pr-6 md:py-6"
          data-vrcforge-subagent-conversation-scroll
          data-chat-history-scroll
          style={{ overflowAnchor: "none" }}
          onClickCapture={(event) => {
            const title = event.target instanceof Element
              && event.target.closest<HTMLElement>("button[data-activity-toggle]:enabled, button[aria-expanded]:enabled, summary");
            if (title && event.currentTarget.contains(title)) beginReading(undefined, title);
          }}
          onPointerDown={(event) => {
            const node = event.currentTarget;
            if (event.target === node && event.clientX >= node.getBoundingClientRect().left + node.clientLeft + node.clientWidth) {
              beginReading(undefined, undefined, "drag");
            }
          }}
          onPointerUp={() => beginReading(undefined, undefined, "release")}
          onPointerCancel={() => beginReading(undefined, undefined, "release")}
          onTouchStart={() => beginReading()}
          onKeyDown={(event) => {
            if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return;
            if (event.target instanceof HTMLElement && (event.target.isContentEditable || event.target.closest("input,textarea,select")
              || (event.key === " " && event.target.closest("button,summary,[role=button]")))) return;
            if (["ArrowUp", "PageUp", "Home"].includes(event.key) || (event.key === " " && event.shiftKey)) beginReading();
            else if (["ArrowDown", "PageDown", "End", " "].includes(event.key)) beginReading(undefined, undefined, "down");
          }}
          onWheel={(event) => {
            if (event.defaultPrevented || event.ctrlKey || event.shiftKey) return;
            if (event.deltaY > 0) beginReading(undefined, undefined, "down");
            else if (event.deltaY < 0) beginReading();
          }}
          onScroll={(event) => onScroll(event.currentTarget)}
        >
          <div className="mx-auto max-w-3xl space-y-6">
          {childQuestions.length > 0 && onAnswerQuestion && onDismissQuestion ? (
            <AgentQuestionCard questions={childQuestions} onAnswerQuestion={onAnswerQuestion}
              onDismissQuestion={onDismissQuestion} onStopContinuation={onStopQuestionContinuation}
              capturePreviewsForQuestion={question => capturePreviewsForQuestion(question)}
              resourceImageContextForQuestion={question => {
                const captures = capturePreviewsForQuestion(question);
                if (!endpoint || !activeTask?.parentChatId || !projectRoot || !captures.length) return undefined;
                return {
                  endpoint,
                  chatId: activeTask.parentChatId,
                  projectPath: projectRoot,
                  sessionId: captures[0].sessionId,
                  clientTurnId: captures[0].clientTurnId || question.originClientTurnId || "",
                };
              }} />
          ) : null}
          <SubAgentConversation key={activeThread.id} endpoint={endpoint} developerOptionsEnabled={developerOptionsEnabled} onCopyItem={onCopyItem} onOpenChatById={onOpenChatById}
            onOpenSubAgent={onSelect}
            childTasks={tasks}
            chatResourceImageContext={chatResourceImageContext}
            timelineCache={timelineCache} selectedTaskId={activeTask.id} onTurnRead={recordReadTurn}
            turns={activeThread.turns.map((turn) => turn.id === activeTask.id ? activeTask : turn)} />
          <div ref={conversationEndRef} />
          </div>
        </div>
          {canResume || canRetry || canCancel || canAdopt || canDismiss ? <div className="shrink-0 px-4 pb-3 pt-2">
            {canResume && activeTask ? (
              <form className="chat-composer-shell mx-auto mb-2 w-full max-w-3xl" onSubmit={(event) => void submitResume(event)}>
                <div className="chat-composer-frame p-3">
                <label htmlFor="subagent-resume-question" className="sr-only">
                  {t("subagent.resumeQuestionLabel")}
                </label>
                <textarea
                  id="subagent-resume-question"
                  className="composite-text-input app-scrollbar block min-h-7 max-h-32 w-full resize-none bg-transparent px-1 text-sm placeholder:text-muted-foreground [field-sizing:content]"
                  rows={1}
                  value={resumeQuestion}
                  onChange={(event) => setResumeQuestion(event.target.value)}
                  placeholder={t(isExecutionWorker ? "subagent.resumeWorkerPlaceholder" : "subagent.resumeQuestionPlaceholder")}
                  required
                  onKeyDown={(event) => {
                    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                      event.preventDefault();
                      void submitResume();
                    }
                  }}
                  disabled={actionBusy || resumeSubmitting}
                  data-vrcforge-subagent-resume-question
                />
                <div className="mt-1 flex items-center justify-between gap-2">
                  <span className="text-2xs text-muted-foreground">{t("subagent.resumeQuestionHint")}</span>
                  <Button
                    type="submit"
                    variant="primary"
                    size="icon-sm" className="shrink-0 rounded-full"
                    data-app-tooltip={t("subagent.resume")}
                    aria-label={t("subagent.resume")}
                    disabled={actionBusy || resumeSubmitting || !resumeQuestion.trim()}
                    data-vrcforge-subagent-resume
                  >
                    {resumeSubmitting ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <ArrowUp className="h-4 w-4" />}
                  </Button>
                </div>
                </div>
              </form>
            ) : null}
            <div className="flex flex-wrap justify-end gap-2">
              {canRetry ? (
                <Button type="button" variant="ghost" size="xs" disabled={actionBusy} onClick={() => onRetry(activeTask.id)}>
                  {t("subagent.retryAsNewTask")}
                </Button>
              ) : null}
              {canCancel && activeTask ? (
                <Button type="button" variant="ghost" size="xs" disabled={actionBusy} onClick={() => onCancel(activeTask.id)}>
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  {t("subagent.cancel")}
                </Button>
              ) : null}
              {canAdopt && activeTask ? (
                  <Button
                    type="button"
                    variant="ghost"
                    size="xs"
                    disabled={actionBusy}
                    onClick={() => onMerge(activeTask, "adopted")}
                  >
                    <Check className="h-3.5 w-3.5" />
                    {t("subagent.mergeAdopt")}
                  </Button>
              ) : null}
              {canDismiss && activeTask ? (
                  <Button
                    type="button"
                    variant="ghost"
                    size="xs"
                    disabled={actionBusy}
                    onClick={() => onMerge(activeTask, "dismissed")}
                  >
                    <Ban className="h-3.5 w-3.5" />
                    {t("subagent.mergeDismiss")}
                  </Button>
              ) : null}
            </div>
          </div> : null}
      </section> : <div className="p-4 text-xs text-muted-foreground">{emptyMessage ?? t("subagent.noTasks")}</div>}
    </section>
  );
}
