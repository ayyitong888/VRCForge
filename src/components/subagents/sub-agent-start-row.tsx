/// <reference lib="es2021.intl" />
import { ChevronRight } from "lucide-react";
import { Fragment, useState } from "react";
import { useTranslation } from "react-i18next";
import type { ChatTimelineEvent } from "../../lib/chat-types";
import { subAgentTimelineTaskId } from "../../lib/chat-timeline-presentation";
import { displaySubAgentStatus, subAgentRoleLabel } from "../../lib/subagent-ui";
import { SubAgentMark } from "./sub-agent-panel";
import worker from "../../../resources/sub-agents/llm_worker.json";
import reviewer from "../../../resources/sub-agents/llm_readonly.json";

export function SubAgentStartRow({ events, active, threads, onOpen }: {
  events: ChatTimelineEvent[];
  active?: ReadonlyMap<string, string>;
  threads?: ReadonlyMap<string, string>;
  onOpen?: (taskId: string) => void;
}) {
  const { t, i18n } = useTranslation();
  const [open, setOpen] = useState(false);
  const members = events.map(event => {
    const taskId = subAgentTimelineTaskId(event);
    const { label, subagentRole, status, subagentStatus } = event.payload;
    const state = active?.get(event.id) || status || subagentStatus || "";
    const defaultRole = [worker, reviewer].find(role => role.id === subagentRole && role.title === label);
    return {
      id: taskId || event.id, taskId, state, thread: taskId && threads?.get(taskId),
      name: defaultRole ? subAgentRoleLabel(defaultRole.id) : label?.trim() || (subagentRole ? subAgentRoleLabel(subagentRole) : ""),
      text: state === "started" ? t("subagent.startedWork") : displaySubAgentStatus(state),
    };
  });
  const groups = new Map<string, typeof members>();
  for (const m of members) {
    const group = groups.get(m.state);
    if (group) group.push(m);
    else groups.set(m.state, [m]);
  }
  const list = new Intl.ListFormat(i18n.resolvedLanguage || i18n.language);
  const directMember = members.length === 1 && members[0].taskId && onOpen ? members[0] : undefined;
  return (
    <div data-subagent-start-group data-agent-process-row className="min-w-0 px-1 text-chat-detail text-muted-foreground">
      <button type="button" aria-expanded={directMember ? undefined : open} data-activity-toggle
        onClick={() => directMember ? onOpen?.(directMember.taskId!) : setOpen(value => !value)}
        className="group/agents flex min-h-6 max-w-full items-center gap-1.5 rounded-sm py-0.5 text-left hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
        <span aria-hidden="true" className="flex shrink-0 -space-x-1">
          {members.slice(0, 3).map(m => <SubAgentMark key={m.id} threadId={m.thread || m.id} compact />)}
        </span>
        <span className="min-w-0 truncate">
          {Array.from(groups, ([state, group], i) => {
            const counted = group.length > 3 || group.some(m => !m.name);
            let index = 0;
            return <Fragment key={state}>{i > 0 && " · "}
              {counted ? t("subagent.agentCount", { count: group.length }) :
                list.formatToParts(group.map(m => m.name)).map((part, j) => {
                  if (part.type === "literal") return <Fragment key={j}>{part.value}</Fragment>;
                  const member = group[index++];
                  return <span key={member.id} data-subagent-activity={member.id} data-subagent-status={state}>
                    {member.name}{group.length === 1 && <> <span>{member.text}</span></>}
                  </span>;
                })}
              {(counted || group.length > 1) && <> {group[0].text}</>}
            </Fragment>;
          })}
        </span>
        <ChevronRight aria-hidden className={`size-3.5 shrink-0 transition-transform ${!directMember && open ? "rotate-90" : "opacity-60 group-hover/agents:opacity-100"}`} />
      </button>
      {!directMember && open && <ul className="ml-2 mt-1 space-y-1 border-l border-border/70 pl-4">
        {members.map(m => <li key={m.id} data-subagent-member={m.id}>
          <button type="button" disabled={!m.taskId || !onOpen} onClick={() => m.taskId && onOpen?.(m.taskId)}
            className="flex min-h-6 max-w-full items-center gap-1.5 rounded-sm text-left enabled:hover:text-foreground enabled:hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
            <SubAgentMark threadId={m.thread || m.id} compact />
            <span className="min-w-0 truncate">{m.name || t("agent.subagentTask")}</span>
            <span className="shrink-0">{m.text}</span>
          </button>
        </li>)}
      </ul>}
    </div>
  );
}
