import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { readChildTimeline } from "../../features/subagents/child-timeline";
import type { SubAgentTask } from "../../lib/api/sub-agents";
import type { ChatTimelineEvent } from "../../lib/chat-types";
import { isFinalAssistantTimelineEvent } from "../../lib/chat-timeline-presentation";
import { ChatMarkdown } from "../chat/chat-markdown";

// A blocked worker's original report remains relevant after startup corrects its waiting state.
// Keep these reads outside the virtualized rows, scoped to the displayed parent chat.
export function useWaitingChildReports(
  endpoint?: string, chatId?: string, sessionId?: string, tasks?: SubAgentTask[],
) {
  const { t } = useTranslation();
  const pending = (tasks || []).filter(task => task.parentChatId === chatId && task.parentSessionId === sessionId
    && task.childSessionId && task.parentClientTurnId
    && ((task.status === "failed" && task.reason === "recovered_blocked_worker")
      || (!task.resultAvailable && !task.result
        && (task.status === "waiting_for_approval" || task.status === "waiting_for_continuation"))));
  const scope = JSON.stringify([endpoint, chatId, sessionId, pending.map(task => [task.id, task.childSessionId, task.revision])]);
  const [reports, setReports] = useState<{ scope: string; parts: Record<string, ChatTimelineEvent[] | null> }>();
  useEffect(() => {
    if (!endpoint || !chatId || !sessionId || !pending.length) return;
    const controller = new AbortController();
    function save(id: string, events: ChatTimelineEvent[] | null) {
      if (controller.signal.aborted) return;
      setReports(previous => ({ scope, parts: { ...(previous?.scope === scope ? previous.parts : {}), [id]: events } }));
    }
    for (const task of pending) {
      void readChildTimeline(endpoint, task.childSessionId!, task.id, controller.signal).then(({ run, events }) => {
        if (!run || run.sessionId !== task.childSessionId || run.clientTurnId !== task.id || run.status !== "blocked") return;
        save(task.id, events.filter(event => isFinalAssistantTimelineEvent(event) && event.payload.summary?.trim()));
      }).catch(() => save(task.id, null));
    }
    return () => controller.abort();
    // List refreshes recreate task objects. Only the owning turn and its revision affect these reads.
  }, [scope]);

  return (parentClientTurnId: string) => reports?.scope === scope && pending.map(task => {
    if (task.parentClientTurnId !== parentClientTurnId) return null;
    const parts = reports.parts[task.id];
    if (parts === null) return <p key={task.id} className="mt-2 text-xs text-muted-foreground">{t("subagent.conversationLoadFailed")}</p>;
    if (!parts?.length) return null;
    return <section key={task.id} data-subagent-report={task.id} className="mt-3 space-y-2 border-l-2 border-border pl-3 text-chat-body">
      <div className="text-xs text-muted-foreground">{t("subagent.conversation")}</div>
      {parts.map(event => <div key={event.id} data-chat-quote-content><ChatMarkdown text={event.payload.summary || ""} /></div>)}
    </section>;
  });
}
