import type { TFunction } from "i18next";
import type { AgentRuntimeRun } from "./api/types";
import type { ChatThread, ConversationItem } from "./chat-types";
import { releasedReply } from "./chat-types";
import { chatHasViewedReply } from "./chat-unread";
import { formatChatSidebarTime, groupSidebarChats, type ChatSidebarGroups } from "./chat-thread";
import { runtimeTurnActivityStatus } from "./runtime-run-status";

export type SidebarChatActivity = "running" | "completed";

export type SidebarChatGroupsWithTimes = ChatSidebarGroups & {
  times: Map<string, string>;
  activityByChat: Map<string, SidebarChatActivity>;
};

export type SidebarEmptyProjectState = {
  name: string;
  meta: string;
} | null;

export function buildChatSidebarView(
  chats: ChatThread[],
  language: string,
  normalizeProjectPath: (value: string) => string,
  nowMs = Date.now(),
  visibleChatId = "",
  runs: AgentRuntimeRun[] = [],
): SidebarChatGroupsWithTimes {
  return {
    ...groupSidebarChats(chats, normalizeProjectPath),
    times: new Map(chats.map((chat) => [chat.id, formatChatSidebarTime(chat, nowMs, language)])),
    activityByChat: new Map(
      chats
        .map((chat) => [chat.id, chatSidebarActivity(chat, visibleChatId, runs)] as const)
        .filter((entry): entry is readonly [string, SidebarChatActivity] => Boolean(entry[1])),
    ),
  };
}

export function chatSidebarActivity(chat: ChatThread, activeChatId = "", runs: AgentRuntimeRun[] = []): SidebarChatActivity | undefined {
  if (chat.items.some(item => {
    if (item.type !== "streaming") return false;
    const session = item.sessionId || chat.sessionId;
    // The stop receipt and the transient stream can arrive in separate updates.
    const stopped = chat.items.some(row => {
      if (row.type !== "agent" || !row.response.dispatchStopped) return false;
      const { sessionId, session_id, turnId, turn_id, clientTurnId } = row.response;
      return clientTurnId === item.clientTurnId && (sessionId || session_id || chat.sessionId) === session
        && (!item.turnId || !(turnId || turn_id) || item.turnId === (turnId || turn_id));
    });
    return !stopped && runtimeTurnActivityStatus(runs, session, item.clientTurnId, item.turnId) !== false;
  })) {
    return "running";
  }
  if (chat.id === activeChatId) return undefined;

  let latestUserIndex = -1;
  for (let index = chat.items.length - 1; index >= 0; index -= 1) {
    if (chat.items[index]?.type === "user") {
      latestUserIndex = index;
      break;
    }
  }
  if (latestUserIndex < 0) {
    const marker = chat[releasedReply]?.completed;
    return marker && !chatHasViewedReply(chat, marker) ? "completed" : undefined;
  }

  let latestAgent: Extract<ConversationItem, { type: "agent" }> | undefined;
  for (let index = chat.items.length - 1; index > latestUserIndex; index -= 1) {
    const item = chat.items[index];
    if (item?.type === "agent") {
      latestAgent = item;
      break;
    }
  }
  if (!latestAgent) {
    return undefined;
  }

  const response = latestAgent.response;
  const responseStatus = String(response.status || "").trim().toLowerCase();
  const nextStep = String(response.plan?.nextStep || "").trim().toLowerCase();
  const pending = response.shell?.status === "pending_approval"
    || Boolean(response.choicePrompt)
    || ["pending_approval", "needs_user_action", "pending", "waiting", "question", "approval_pending"].includes(responseStatus)
    || ["pending_approval", "needs_user_action", "pending", "waiting", "question", "approval_pending"].includes(nextStep);
  const failed = ["failed", "error", "cancelled", "rejected", "denied", "interrupted"].includes(responseStatus)
    || ["failed", "error", "cancelled", "rejected", "denied", "interrupted"].includes(nextStep);
  const completed = responseStatus === "completed" || ["done", "completed"].includes(nextStep);
  if (pending || failed || response.ok === false || !completed) {
    return undefined;
  }
  return chatHasViewedReply(chat, latestAgent.id) ? undefined : "completed";
}

export function buildEmptyProjectState({
  t,
  projectCount,
  loading,
  error,
  hasStartupIssue,
  runtimeConnected,
}: {
  t: TFunction;
  projectCount: number;
  loading: boolean;
  error: string;
  hasStartupIssue: boolean;
  runtimeConnected: boolean;
}): SidebarEmptyProjectState {
  if (projectCount > 0) {
    return null;
  }
  if (loading && !error) {
    return { name: t("agent.emptyProjectState.scanning"), meta: "wait" };
  }
  if (hasStartupIssue || !runtimeConnected) {
    return { name: t("agent.modeLabel.notConnected"), meta: "retry" };
  }
  if (error) {
    return { name: t("agent.emptyProjectState.refreshFailed"), meta: "retry" };
  }
  return { name: t("agent.emptyProjectState.noUnityProject"), meta: "empty" };
}
