import { AlertCircle, Loader2, Square, X } from "lucide-react";
import { useEffect, useMemo, useRef, useState, type ComponentProps } from "react";
import { useTranslation } from "react-i18next";
import type { SubAgentRole } from "../../lib/api";
import { elapsedSecondsSince } from "../../lib/chat-streaming";
import { canCancelSubAgentTask } from "../../lib/subagent-merge";
import { groupSubAgentThreads } from "../../lib/subagent-threads";
import { displaySubAgentStatus, formatUnifiedDuration, isActiveSubAgentStatus, stripSubAgentMarkdown, subAgentLocalizedName, subAgentModelDisplay, subAgentRoleLabel, subAgentStatusTone, subAgentTaskIssueText } from "../../lib/subagent-ui";
import { Badge } from "../ui/badge";
import { SubAgentMark } from "./sub-agent-panel";
import { SubAgentWorkspaceSurface } from "./sub-agent-workspace-surface";
import { Button } from "../ui/button";

type SurfaceProps = ComponentProps<typeof SubAgentWorkspaceSurface>;

export type SubAgentSidebarProps = Omit<SurfaceProps, "onClose" | "onCloseSidebar"> & {
  onSelect: (taskId: string) => void;
  openThread: boolean;
  onBack: () => void;
  onClose: () => void;
  loading: boolean;
  error: string;
};

function threadElapsedSeconds(thread: ReturnType<typeof groupSubAgentThreads>[number], now: number): number | undefined {
  let total = 0;
  let hasAny = false;
  for (const turn of thread.turns) {
    const active = isActiveSubAgentStatus(turn.status);
    const end = active ? now : Date.parse(turn.stoppedAt || turn.updatedAt || "");
    const seconds = Number.isFinite(end) ? elapsedSecondsSince(turn.startedAt, end) : undefined;
    if (seconds !== undefined) {
      total += seconds;
      hasAny = true;
    }
  }
  return hasAny ? total : undefined;
}

function ThreadListRow({
  thread,
  disambiguate,
  onSelect,
  onCancel,
  busy,
  roles,
  now,
}: {
  thread: ReturnType<typeof groupSubAgentThreads>[number];
  disambiguate?: boolean;
  onSelect: (taskId: string) => void;
  onCancel: (taskId: string) => void;
  busy: boolean;
  roles: SubAgentRole[];
  now: number;
}) {
  const { t } = useTranslation();
  const task = thread.task;
  const tone = subAgentStatusTone(task.status);
  const statusClass = tone === "ok"
    ? "text-success"
    : tone === "warn"
      ? "text-warning"
      : tone === "danger"
        ? "text-destructive"
        : "text-muted-foreground";
  const elapsed = threadElapsedSeconds(thread, now);
  const timeLabel = formatUnifiedDuration(elapsed);
  const baseName = subAgentLocalizedName(task, roles);
  const taskHint = disambiguate ? stripSubAgentMarkdown((thread.turns[0]?.task || task.task || "").split(/\r?\n/)[0] || "").slice(0, 28) : "";
  const showHint = Boolean(taskHint && !baseName.includes(taskHint));
  const tooltipName = showHint ? `${baseName} · ${taskHint}` : baseName;
  const roleLabel = task.role ? subAgentRoleLabel(task.role, roles) : "";
  const modelInfo = subAgentModelDisplay(task);
  const errorText = subAgentTaskIssueText(task);
  const rawSummary = errorText
    || (task.summary && task.summary.trim() !== "Worker finished." ? task.summary : "")
    || task.task
    || "";
  const firstLine = rawSummary.trim().split(/\r?\n/).filter((line) => line.trim()).at(0) || "";
  const summary = stripSubAgentMarkdown(firstLine);

  return (
    <div className="flex min-w-0 items-stretch gap-1" data-vrcforge-subagent-thread-row={thread.id}>
      <Button
        type="button"
        variant="ghost"
        className="h-auto min-h-12 min-w-0 flex-1 justify-start gap-2.5 px-2 py-1.5 text-left"
        onClick={() => onSelect(task.id)}
        data-app-tooltip={summary || tooltipName}
        data-vrcforge-open-subagent-thread={thread.id}
      >
        <SubAgentMark threadId={thread.id} />
        <span className="min-w-0 flex-1">
          <span className="flex min-w-0 items-center gap-1.5">
            <span className="min-w-0 flex-1 truncate text-sm font-medium text-foreground">
              <span>{baseName}</span>
              {showHint ? <span className="font-normal text-muted-foreground"> · {taskHint}</span> : null}
            </span>
            {roleLabel && roleLabel !== baseName ? (
              <Badge tone="muted" className="h-4 shrink-0 px-1.5 text-2xs font-normal" data-subagent-role={task.role}>
                {roleLabel}
              </Badge>
            ) : null}
            {timeLabel ? <span className="shrink-0 text-xs tabular-nums text-muted-foreground">{timeLabel}</span> : null}
          </span>
          <span className="mt-0.5 flex min-w-0 items-center gap-2 text-xs">
            <span className={`shrink-0 ${statusClass}`}>{displaySubAgentStatus(task.status)}</span>
            {modelInfo.hasExplicitRoute && modelInfo.assignedLabel ? (
              <span className="max-w-[9rem] shrink-0 truncate text-2xs text-muted-foreground/85" data-subagent-assigned-model>
                {modelInfo.assignedLabel}
              </span>
            ) : null}
            {summary ? <span className="min-w-0 flex-1 truncate text-muted-foreground">{summary}</span> : null}
          </span>
        </span>
      </Button>
      {canCancelSubAgentTask(task) ? (
        <Button type="button" variant="ghost" className="h-auto min-h-12 w-9 shrink-0 px-0 text-muted-foreground hover:text-destructive"
          onClick={(event) => { event.stopPropagation(); onCancel(task.id); }} disabled={busy}
          data-app-tooltip={t("subagent.cancel")} aria-label={t("subagent.cancel")} data-vrcforge-stop-subagent={thread.id}>
          {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Square className="h-3.5 w-3.5" />}
        </Button>
      ) : null}
    </div>
  );
}

function ThreadSection({
  title,
  threads,
  onSelect,
  onCancel,
  busyTaskIds,
  roles,
  done = false,
  now,
}: {
  title: string;
  threads: ReturnType<typeof groupSubAgentThreads>;
  onSelect: (taskId: string) => void;
  onCancel: (taskId: string) => void;
  busyTaskIds: ReadonlySet<string>;
  roles: SubAgentRole[];
  done?: boolean;
  now: number;
}) {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const visibleThreads = expanded ? threads : threads.slice(0, 10);
  const remaining = threads.length - visibleThreads.length;
  if (!threads.length) return null;
  const taskHintsByName = new Map<string, Set<string>>();
  for (const thread of visibleThreads) {
    const label = subAgentLocalizedName(thread.task, roles);
    const hint = stripSubAgentMarkdown((thread.turns[0]?.task || thread.task.task || "").split(/\r?\n/)[0] || "").slice(0, 28);
    if (!taskHintsByName.has(label)) taskHintsByName.set(label, new Set());
    if (hint) taskHintsByName.get(label)!.add(hint);
  }

  return (
    <section className="min-w-0" data-vrcforge-subagent-section={done ? "done" : "active"}>
      <h2 className="mb-1 flex shrink-0 items-center gap-1.5 px-2 text-xs font-medium text-muted-foreground">
        <span>{title}</span>
        <span className="ml-auto">{threads.length}</span>
      </h2>
      <div className="space-y-1">
        <div className="space-y-1">
          {visibleThreads.map((thread) => <ThreadListRow key={thread.id} thread={thread}
            disambiguate={(taskHintsByName.get(subAgentLocalizedName(thread.task, roles))?.size || 0) > 1}
            onSelect={onSelect} onCancel={onCancel} busy={busyTaskIds.has(thread.task.id)} roles={roles} now={now} />)}
        </div>
        {remaining > 0 ? <Button type="button" variant="ghost" size="sm" className="mt-1 w-full justify-start px-2 text-muted-foreground"
          onClick={() => setExpanded(true)} data-vrcforge-subagent-show-more={done ? "done" : "active"}>
          {t("subagent.showMore", { count: remaining })}
        </Button> : null}
      </div>
    </section>
  );
}

export function SubAgentSidebar({
  openThread,
  onBack,
  onClose,
  loading,
  error,
  tasks,
  roles = [],
  onSelect,
  ...surfaceProps
}: SubAgentSidebarProps) {
  const { t } = useTranslation();
  const threads = useMemo(() => groupSubAgentThreads(tasks), [tasks]);
  const active = threads.filter(({ task }) => isActiveSubAgentStatus(task.status));
  const done = threads.filter(({ task }) => !isActiveSubAgentStatus(task.status));
  const listTitleRef = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (!openThread) listTitleRef.current?.focus({ preventScroll: true });
  }, [openThread]);
  const [now, setNow] = useState(Date.now);
  const hasLiveElapsed = active.some(({ task }) => task.startedAt);
  useEffect(() => {
    if (openThread || !hasLiveElapsed) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [openThread, hasLiveElapsed]);

  return (
    <aside className="flex h-full min-h-0 min-w-0 flex-col border-l border-border bg-transparent" aria-label={t("workspace.subAgents")} data-vrcforge-subagent-sidebar>
      {!openThread ? <header className="flex h-12 shrink-0 items-center justify-between gap-2 border-b border-border px-3">
        <h2 ref={listTitleRef} tabIndex={-1} className="truncate text-sm font-medium text-foreground outline-none">{t("workspace.subAgents")}</h2>
        <Button type="button" variant="ghost" size="icon-sm" className="shrink-0 p-0" onClick={onClose}
          data-app-tooltip={t("common.close")} aria-label={t("common.close")} data-vrcforge-close-subagent-sidebar>
          <X className="h-4 w-4" />
        </Button>
      </header> : null}

      {error ? <div className="flex shrink-0 items-start gap-1.5 px-3 py-2 text-xs text-destructive" role="alert">
        <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        <span className="min-w-0 break-words">{error}</span>
      </div> : null}
      {openThread ? (
        <div className="min-h-0 flex-1 overflow-hidden" data-vrcforge-subagent-sidebar-thread>
          <SubAgentWorkspaceSurface key={surfaceProps.endpoint} {...surfaceProps} onSelect={onSelect} roles={roles} tasks={tasks} selected={surfaceProps.selected}
            emptyMessage={error ? "" : t("common.loading")} onClose={onBack} onCloseSidebar={onClose} />
        </div>
      ) : null}
        <div style={{ display: openThread ? "none" : undefined }} className="app-scrollbar min-h-0 flex-1 space-y-5 overflow-y-auto p-3" data-vrcforge-subagent-sidebar-list>
          {loading && !threads.length && !error ? <div className="flex shrink-0 items-center gap-2 px-1 text-xs text-muted-foreground">
            <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
            <span>{t("common.loading")}</span>
          </div> : null}
          <ThreadSection title={t("subagent.active")} threads={active} onSelect={onSelect} onCancel={surfaceProps.onCancel}
            busyTaskIds={surfaceProps.busyTaskIds} roles={roles} now={now} />
          <ThreadSection title={t("subagent.done")} threads={done} onSelect={onSelect} onCancel={surfaceProps.onCancel}
            busyTaskIds={surfaceProps.busyTaskIds} roles={roles} now={now} done />
          {!loading && !error && !threads.length ? <p className="px-2 py-2 text-xs text-muted-foreground">{t("subagent.noTasks")}</p> : null}
        </div>
    </aside>
  );
}
