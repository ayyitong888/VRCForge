import { useEffect, useState } from "react";
import { ArrowUpRight, ChevronRight } from "lucide-react";
import { useTranslation } from "react-i18next";
import { readChildTimeline } from "../../features/subagents/child-timeline";
import type { SubAgentTask } from "../../lib/api/sub-agents";
import type { ChatTimelineEvent } from "../../lib/chat-types";
import { isFinalAssistantTimelineEvent } from "../../lib/chat-timeline-presentation";
import { ChatMarkdown } from "../chat/chat-markdown";

// A blocked worker's original report remains relevant after startup corrects its waiting state.
// Keep these reads outside the virtualized rows, scoped to the displayed parent chat.
export function useChildReports(
  endpoint?: string, chatId?: string, sessionId?: string, tasks?: SubAgentTask[],
  onOpenSubAgent?: (id: string) => void,
) {
  const { t } = useTranslation();
  const pending = (endpoint && chatId && sessionId ? tasks || [] : []).filter(task => task.parentChatId === chatId && task.parentSessionId === sessionId
    && task.childSessionId && task.parentClientTurnId
    && ((task.status === "failed" && task.reason === "recovered_blocked_worker")
      || (!task.resultAvailable && !task.result
        && (task.status === "waiting_for_approval" || task.status === "waiting_for_continuation"))));
  const scope = JSON.stringify([endpoint, chatId, sessionId]);
  type Receipt = { revision: SubAgentTask["revision"]; events: ChatTimelineEvent[] | null };
  const [reports, setReports] = useState<{ scope: string; parts: Record<string, Receipt> }>();
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const keyOf = (task: SubAgentTask) => JSON.stringify([scope, task.id, task.childSessionId]);
  const parts = reports?.scope === scope ? reports.parts : {};
  // A sibling starting or stopping must not remove a measured report from the viewport.
  const readable = pending.filter(task => task.reason !== "recovered_blocked_worker" || expanded[keyOf(task)]);
  const requestKey = JSON.stringify(readable.map(task => [keyOf(task), task.revision]));
  useEffect(() => {
    const requests = readable.filter(task => {
      const receipt = parts[keyOf(task)];
      return !receipt || (!receipt.events?.length && receipt.revision !== task.revision);
    });
    if (!endpoint || !requests.length) return;
    const controller = new AbortController();
    function save(task: SubAgentTask, events: ChatTimelineEvent[] | null) {
      if (controller.signal.aborted) return;
      setReports(previous => ({ scope, parts: { ...(previous?.scope === scope ? previous.parts : {}), [keyOf(task)]: { revision: task.revision, events } } }));
    }
    for (const task of requests) {
      void readChildTimeline(endpoint, task.childSessionId!, task.id, controller.signal).then(({ run, events }) => {
        if (!run || run.sessionId !== task.childSessionId || run.clientTurnId !== task.id || run.status !== "blocked") {
          save(task, task.reason === "recovered_blocked_worker" ? null : []);
          return;
        }
        save(task, events.filter(event => isFinalAssistantTimelineEvent(event) && event.payload.summary?.trim()));
      }).catch(() => save(task, null));
    }
    return () => controller.abort();
  }, [scope, requestKey]);

  return (parentClientTurnId: string) => pending.map(task => {
    if (task.parentClientTurnId !== parentClientTurnId) return null;
    const key = keyOf(task);
    const events = parts[key]?.events;
    const recovered = task.reason === "recovered_blocked_worker";
    if (events === null && !recovered) return <p key={key} className="mt-2 text-xs text-muted-foreground">{t("subagent.conversationLoadFailed")}</p>;
    if (!events?.length && !recovered) return null;
    const open = Boolean(expanded[key]);
    const title = (events?.[0]?.payload.summary || task.summary || "").split("\n", 1)[0].replace(/\*\*|`/g, "");
    return <section key={key} data-subagent-report={task.id} className="mt-3 min-w-0 text-chat-body">
      <div className="flex items-center gap-2">
        <button type="button" data-activity-toggle aria-expanded={open}
          className="flex min-w-0 items-center gap-2 rounded-sm py-1 text-left text-chat-detail hover:bg-muted/40"
          onClick={() => setExpanded(previous => ({ ...previous, [key]: !open }))}>
          <ChevronRight aria-hidden className={`size-4 shrink-0 ${open ? "rotate-90" : ""}`} />
          <span className="shrink-0 text-muted-foreground">{t("subagent.conversation")}</span>
          <span className="truncate font-medium">{title}</span>
        </button>
        {onOpenSubAgent && <button type="button" aria-label={t("chat.openConversation")} data-app-tooltip={t("chat.openConversation")}
          className="shrink-0 rounded p-1 text-muted-foreground hover:bg-muted hover:text-foreground"
          onClick={() => onOpenSubAgent(task.id)}><ArrowUpRight className="size-4" /></button>}
      </div>
      {open && <div className="mt-2 space-y-2 border-l-2 border-border pl-3">
        {events?.length ? events.map(event => <div key={event.id} data-chat-quote-content>
          <ChatMarkdown text={event.payload.summary || ""} />
        </div>) : events === undefined ? t("common.loading") : t("subagent.conversationLoadFailed")}
      </div>}
    </section>;
  });
}
