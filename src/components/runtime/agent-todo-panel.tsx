import { Check, CircleAlert, Minus, Pause } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import type { AgentProgress } from "../../lib/api";
import { cn } from "../../lib/utils";
import { RuntimeSection } from "./runtime-sidebar-ui";

const todoMarkers = new Map([
  ["completed", { icon: Check, label: "workspace.progressCompleted" }],
  ["blocked", { icon: Pause, label: "workspace.progressBlocked" }],
  ["failed", { icon: CircleAlert, label: "skillStatus.failed" }],
  ["cancelled", { icon: Minus, label: "workspace.progressCancelled" }],
]);

type TodoPanelProps = {
  progress: AgentProgress[];
  activeTodoIds?: ReadonlySet<string>;
  onOpenTodo?: (progress: AgentProgress) => void;
};

function TodoItems({ progress, activeTodoIds, onOpenTodo }: TodoPanelProps) {
  const { t } = useTranslation();

  return (
    <ol className="m-0 grid list-none gap-2 p-0">
      {progress.map((item, index) => {
        const status = (item.status || "pending").toLowerCase();
        const active = status === "in_progress" || status === "running";
        const marker = todoMarkers.get(status);
        const Icon = marker?.icon;
        const label = t(marker?.label ?? (active ? "workspace.progressInProgress" : "workspace.progressPending"));
        const title = item.title || item.progressId;
        const titleClassName = cn("min-w-0 break-words text-sm leading-6",
          active ? "font-medium text-foreground" : "text-muted-foreground",
          status === "completed" && "line-through",
          (status === "blocked" || status === "failed") && "text-foreground",
        );
        return (
          <li
            key={item.progressId}
            className="grid min-w-0 grid-cols-[1.5rem_minmax(0,1fr)] items-start gap-3 px-1 py-0.5"
            data-vrcforge-agent-todo-item={item.progressId}
            data-vrcforge-agent-todo-status={status}
            aria-current={active ? "step" : undefined}
          >
            <span role="img" aria-label={label} className={cn(
              "flex h-6 w-6 items-center justify-center rounded-full text-xs tabular-nums text-muted-foreground",
              !active && !marker && "border border-primary/30",
              (active || status === "completed") && "bg-primary text-primary-foreground",
              activeTodoIds?.has(item.progressId) && "motion-safe:animate-pulse",
              status === "blocked" && "border border-muted-foreground/40 bg-muted/60",
              status === "failed" && "text-destructive",
            )}>
              {Icon ? (
                <Icon
                  className={cn("h-3.5 w-3.5", status === "blocked" && "fill-current")}
                  strokeWidth={status === "completed" ? 2.5 : 2}
                  // The check path spans y=6..17, so its center is 11.5.
                  viewBox={status === "completed" ? "0 -0.5 24 24" : "0 0 24 24"}
                  aria-hidden="true"
                />
              ) : <span className="[text-box:trim-both_cap_alphabetic]">{index + 1}</span>}
            </span>
            {onOpenTodo && item.sessionId ? (
              <button type="button" className={cn(titleClassName, "rounded-sm text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring")}
                onClick={() => onOpenTodo(item)}>
                {title}
              </button>
            ) : <span className={titleClassName}>{title}</span>}
          </li>
        );
      })}
    </ol>
  );
}

export function todoProgressCount(progress: AgentProgress[]) {
  if (!progress.length) return 0;
  const completed = progress.filter(item => item.status?.trim().toLowerCase() === "completed").length;
  return `${completed}/${progress.length}`;
}

export function AgentTodoPanel({ progress, activeTodoIds, onOpenTodo }: TodoPanelProps) {
  const { t } = useTranslation();
  const [manualCollapsed, setManualCollapsed] = useState<boolean | null>(null);
  const collapsed = manualCollapsed ?? progress.length === 0;

  return (
    <RuntimeSection data-vrcforge-agent-todo title={t("workspace.todo")} count={todoProgressCount(progress)}
      collapsed={collapsed} onToggle={() => setManualCollapsed(!collapsed)}
      contentClassName="app-scrollbar max-h-72 overflow-y-auto">
      {progress.length
        ? <TodoItems progress={progress} activeTodoIds={activeTodoIds} onOpenTodo={onOpenTodo} />
        : <div className="py-1 text-xs text-muted-foreground">{t("workspace.noProgress")}</div>}
    </RuntimeSection>
  );
}

export function AgentTodoPanelEmbedded({ progress, activeTodoIds, onOpenTodo }: TodoPanelProps) {
  if (!progress.length) return null;

  return (
    <div
      className="space-y-0.5"
      data-vrcforge-agent-todo
    >
      <TodoItems progress={progress} activeTodoIds={activeTodoIds} onOpenTodo={onOpenTodo} />
    </div>
  );
}
