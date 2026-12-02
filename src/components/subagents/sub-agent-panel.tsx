import { Bot, ChevronRight, Loader2 } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { SubAgentTask } from "../../lib/api";
import { groupSubAgentThreads, type SubAgentThreadGroup } from "../../lib/subagent-threads";
import { isActiveSubAgentStatus } from "../../lib/subagent-ui";
import { RuntimeSection } from "../runtime/runtime-sidebar-ui";
import { InlineAlert } from "../ui/inline-alert";

const MARK_COLORS = [
  "bg-violet-500/15 text-violet-700 dark:text-violet-300",
  "bg-sky-500/15 text-sky-700 dark:text-sky-300",
  "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300",
  "bg-amber-500/15 text-amber-700 dark:text-amber-300",
  "bg-rose-500/15 text-rose-700 dark:text-rose-300",
];

const STATUS_GROUPS = [
  { status: "failed", label: "subagent.statusFailedCount", color: "bg-rose-500/15 text-rose-700 dark:text-rose-300" },
  { status: "interrupted", label: "subagent.statusInterruptedCount", color: "bg-violet-500/15 text-violet-700 dark:text-violet-300" },
  { status: "paused", label: "subagent.statusPausedCount", color: "bg-amber-500/15 text-amber-700 dark:text-amber-300" },
  { status: "running", label: "subagent.statusRunning", color: "bg-sky-500/15 text-sky-700 dark:text-sky-300" },
  { status: "completed", label: "subagent.statusCompletedCount", color: "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300" },
  { status: "cancelled", label: "subagent.statusCancelledCount", color: "bg-muted text-muted-foreground" },
  { status: "unknown", label: "subagent.statusUnknownCount", color: "bg-muted text-muted-foreground" },
] as const;

type PanelStatus = typeof STATUS_GROUPS[number]["status"];

function threadMarkColor(threadId: string): string {
  let hash = 0x811c9dc5;
  for (let index = 0; index < threadId.length; index += 1) {
    hash = Math.imul(hash ^ threadId.charCodeAt(index), 0x01000193);
  }
  return MARK_COLORS[(hash >>> 0) % MARK_COLORS.length];
}

export function SubAgentMark({
  threadId, compact = false, color = threadMarkColor(threadId),
}: {
  threadId: string; compact?: boolean; color?: string;
}) {
  return (
    <span className={`inline-flex ${compact ? "h-4 w-4" : "h-6 w-6"} shrink-0 items-center justify-center rounded-full ${color}`} aria-hidden="true">
      <Bot className="h-3.5 w-3.5" />
    </span>
  );
}

export function SubAgentPanel({
  tasks,
  loading,
  error,
  onOpen,
}: {
  tasks: SubAgentTask[];
  loading: boolean;
  error: string;
  onOpen: () => void;
}) {
  const { t } = useTranslation();
  const [collapsed, setCollapsed] = useState(false);
  const threads = groupSubAgentThreads(tasks);
  if (threads.length === 0 && !loading && !error) return null;

  const groups = new Map<PanelStatus, SubAgentThreadGroup[]>();
  for (const thread of threads) {
    const state = thread.task.status;
    const status = isActiveSubAgentStatus(state) ? "running"
      : STATUS_GROUPS.find((group) => group.status === state)?.status ?? "unknown";
    const bucket = groups.get(status);
    if (bucket) bucket.push(thread);
    else groups.set(status, [thread]);
  }
  const populated = STATUS_GROUPS.flatMap((group) => {
    const members = groups.get(group.status);
    return members ? [{ ...group, members }] : [];
  });
  const marks = [
    ...populated.map(({ members, color }) => ({ id: members[0].id, color })),
    ...populated.flatMap(({ members, color }) => members.slice(1, 4).map(({ id }) => ({ id, color }))),
  ].slice(0, 4);
  const title = t("workspace.subAgents");
  const summary = !populated.length ? [loading ? t("common.loading") : t("subagent.noTasks")]
    : populated.length === 1 && populated[0].status === "completed" ? [t("subagent.statusDone")]
      : populated.map(({ label, members }) => t(label, { count: members.length }));
  return (
    <RuntimeSection title={title} collapsed={collapsed} onToggle={() => setCollapsed((value) => !value)}
      count={threads.length}>
      <button type="button" aria-label={`${title}, ${summary.join(", ")}`} onClick={onOpen}
        className="flex min-h-10 w-full min-w-0 items-center gap-2 rounded-md px-1 py-1.5 text-left text-muted-foreground hover:bg-muted/70 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        data-vrcforge-open-subagent-surface>
        <span className="flex min-w-0 flex-1 flex-wrap items-center gap-2">
          {marks.length ? <span className="flex shrink-0 -space-x-0.5">
            {marks.map(({ id, color }) => <SubAgentMark key={id} threadId={id} color={color} />)}
          </span> : null}
          <span className={`flex min-w-0 flex-wrap gap-x-2 gap-y-0.5 text-xs ${summary.length > 2 ? "grow basis-32" : "flex-1"}`}>
            {summary.map((label) => <span key={label} className="max-w-full break-words">{label}</span>)}
          </span>
        </span>
        {loading && !threads.length ? <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin" aria-hidden="true" /> : null}
        <ChevronRight className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
      </button>
      {error ? <InlineAlert tone="error" className="mt-1">{error}</InlineAlert> : null}
    </RuntimeSection>
  );
}
