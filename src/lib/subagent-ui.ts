import i18n from "../i18n";
import { subAgentReportedModel } from "./subagent-state";
import type { SubAgentRole, SubAgentTask } from "./api/sub-agents";
import { isSubAgentTimelineTool, subAgentLifecycleItems, subAgentTimelineTaskId } from "./chat-timeline-presentation";
import type { ChatProcessRound } from "./chat-process-rounds";
import type { ChatTimelineEvent } from "./chat-types";
import { chatModelName } from "./chat-model-name";
import { legacyHttpStatus } from "./chat-terminal-issues";

const BUILT_IN_ROLES = new Set([
  "project_index_review",
  "outfit_package_inspection",
  "validation_triage",
  "selected_context_review",
  "package_install_diagnosis",
  "outfit_import_plan_review",
  "skill_delegate",
  "llm_worker",
  "llm_readonly",
]);

export function subAgentRoleLabel(role: string, configuredRoles: SubAgentRole[] = []): string {
  if (!BUILT_IN_ROLES.has(role)) {
    const configuredTitle = configuredRoles.find((item) => item.id === role)?.title?.trim();
    if (configuredTitle) return configuredTitle;
  }
  switch (role) {
    case "project_index_review":
      return i18n.t("subagent.roles.projectIndexReview");
    case "outfit_package_inspection":
      return i18n.t("subagent.roles.outfitPackageInspection");
    case "validation_triage":
      return i18n.t("subagent.roles.validationTriage");
    case "selected_context_review":
      return i18n.t("contextMenu.askInNewSession");
    case "package_install_diagnosis":
      return i18n.t("subagent.roles.packageInstallDiagnosis");
    case "outfit_import_plan_review":
      return i18n.t("subagent.roles.outfitImportPlanReview");
    case "skill_delegate":
      return i18n.t("subagent.roles.skillDelegate");
    case "llm_worker":
      return i18n.t("subagent.roles.llmWorker", { defaultValue: "Execution worker" });
    case "llm_readonly":
      return i18n.t("subagent.roles.llmReadonly", { defaultValue: "Read-only worker" });
    default:
      return role || i18n.t("subagent.roles.fallback");
  }
}

const DEFAULT_ROLE_DISPLAY_NAMES: Record<string, string> = {
  "execution worker": "llm_worker",
  "read-only llm sub-agent": "llm_readonly",
  "read-only worker": "llm_readonly",
};

export function subAgentLocalizedName(
  task: Pick<SubAgentTask, "id" | "displayName" | "role" | "handler">,
  configuredRoles: SubAgentRole[] = [],
): string {
  const raw = (task.displayName || "").trim();
  const normalized = raw.toLowerCase();
  const mappedRole = DEFAULT_ROLE_DISPLAY_NAMES[normalized];
  if (mappedRole) return subAgentRoleLabel(BUILT_IN_ROLES.has(task.role || "") ? task.role! : mappedRole, configuredRoles);
  if (raw) return raw;
  return subAgentRoleLabel(task.role || task.handler || "", configuredRoles) || task.id;
}

export function stripSubAgentMarkdown(text: string): string {
  return text
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, "$1")
    .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
    .replace(/`([^`]+)`/g, "$1")
    .replace(/(\*\*|__)(.*?)\1/g, "$2")
    .replace(/^\s{0,3}#{1,6}\s+/gm, "")
    .replace(/^\s*[-*+]\s+/gm, "")
    .replace(/\s+/g, " ")
    .trim();
}

export function formatUnifiedDuration(seconds: number | undefined): string {
  if (seconds === undefined || !Number.isFinite(seconds)) return "";
  const total = Math.max(0, Math.round(seconds));
  const minutes = Math.floor(total / 60);
  const hours = Math.floor(minutes / 60);
  if (hours > 0) return i18n.t("format.hoursMinutes", { h: hours, m: minutes % 60 });
  if (minutes > 0) return i18n.t("format.minutesSeconds", { m: minutes, s: total % 60 });
  return i18n.t("format.seconds", { n: total });
}

export function subAgentStatusTone(status: string): "ok" | "warn" | "danger" | "muted" {
  if (status === "completed") {
    return "ok";
  }
  if (status === "failed") {
    return "danger";
  }
  if (isActiveSubAgentStatus(status)) {
    return "warn";
  }
  return "muted";
}

export function isActiveSubAgentStatus(status: string): boolean {
  return status === "queued"
    || status === "running"
    || status === "cancelling"
    || status === "waiting_for_approval"
    || status === "waiting_for_continuation";
}

export function projectSubAgentRegistry(tasks: SubAgentTask[], fallbackLabel: string) {
  const activeEvents = new Map<string, string>();
  const items = tasks.flatMap((task) => {
    if (!task.parentClientTurnId && !task.parentTurnId) return [];
    const lifecycle = subAgentLifecycleItems(task, fallbackLabel);
    const latest = lifecycle.at(-1);
    if (latest && isActiveSubAgentStatus(task.status)) activeEvents.set(latest.id, task.status);
    return lifecycle;
  });
  return { items, activeEvents };
}

// The parent can receive a separate turn for each child receipt. Only join
// uninterrupted dispatches. A new message or action keeps its own place.
export function groupChildContinuations(
  members: ChatProcessRound["members"], threads: ReadonlyMap<string, string>,
  steering: ReadonlyMap<ChatProcessRound["members"][number], readonly unknown[]>,
) {
  const groups = new Map<string, ChatTimelineEvent[]>();
  const childActivity = (event: ChatTimelineEvent) =>
    event.kind === "subagent" || event.kind === "phase" || event.kind === "planner"
    || (isSubAgentTimelineTool(event.payload.tool) && !["failed", "error", "not_executed"].includes(event.payload.status || ""));
  let previous: ChatTimelineEvent[] | undefined;
  for (const item of members) {
    const events = item.timeline || [];
    const children = new Map<string, ChatTimelineEvent>();
    for (const event of events) {
      const task = subAgentTimelineTaskId(event);
      if (task && event.sequence >= (children.get(task)?.sequence ?? 0)) children.set(task, event);
    }
    if (children.size !== 1 || item.type !== "agent" || item.response.timelineTruncated || steering.get(item)?.length) {
      previous = undefined;
      continue;
    }
    const [[task, child]] = children;
    const onlyChild = item.response.continuationSource === "sub_agent_finished" && events.every(childActivity);
    if (previous && onlyChild) {
      const thread = threads.get(task) || task;
      const index = previous.findIndex(event => {
        const id = subAgentTimelineTaskId(event)!;
        return (threads.get(id) || id) === thread;
      });
      if (index === -1) previous.push(child);
      else previous[index] = child;
      groups.set(task, []);
    } else {
      previous = [child];
      groups.set(task, previous);
    }
    const start = events.findIndex(event => event.kind === "subagent");
    if (!events.slice(start).every(childActivity)) previous = undefined;
  }
  return groups;
}

export function displaySubAgentStatus(status: string): string {
  switch (status) {
    case "created":
      return i18n.t("subagent.statusCreated");
    case "started":
      return i18n.t("subagent.statusStarted");
    case "cancel_requested":
      return i18n.t("subagent.statusCancelRequested");
    case "queued":
      return i18n.t("subagent.statusQueued");
    case "running":
      return i18n.t("subagent.statusRunningOne");
    case "cancelling":
      return i18n.t("subagent.statusCancelling");
    case "completed":
      return i18n.t("subagent.statusCompleted");
    case "paused":
      return i18n.t("subagent.statusPaused");
    case "failed":
      return i18n.t("subagent.statusFailed");
    case "cancelled":
      return i18n.t("subagent.statusCancelled");
    case "waiting_for_approval":
      return i18n.t("subagent.statusWaitingForApproval", { defaultValue: "Waiting for approval" });
    case "waiting_for_continuation":
      return i18n.t("subagent.statusWaitingForContinuation", { defaultValue: "Waiting to continue" });
    case "interrupted":
      return i18n.t("subagent.statusInterrupted");
    default:
      return status || i18n.t("subagent.statusReady");
  }
}

export function formatSubAgentRouteLabel(provider?: string, model?: string, thinkingLevel?: string): string {
  const base = chatModelName(model, provider);
  const thinking = thinkingLevel?.trim() || "";
  if (!thinking) return base;
  const thinkingLabel = i18n.t(`provider.reasoning_${thinking}`, thinking);
  return base ? `${base} (${thinkingLabel})` : thinkingLabel;
}

export function subAgentModelDisplay(task: SubAgentTask, fallbackReportedModel?: string) {
  const assignedProvider = (task.providerRoute?.provider || task.provider || "").trim();
  const assignedModel = (task.providerRoute?.model || task.model || "").trim();
  const assignedThinkingLevel = (task.providerRoute?.thinkingLevel || task.thinkingLevel || "").trim();
  const reportedModel = subAgentReportedModel(task) || fallbackReportedModel?.trim() || "";
  const assignedLabel = formatSubAgentRouteLabel(assignedProvider, assignedModel, assignedThinkingLevel);
  const hasExplicitRoute = Boolean(
    task.providerRoute?.provider?.trim()
    || task.providerRoute?.model?.trim()
    || task.providerRoute?.thinkingLevel?.trim()
    || task.provider?.trim()
    || task.thinkingLevel?.trim()
    || (task.handler === "llm_worker" && assignedModel),
  );
  const modelDiffers = Boolean(
    reportedModel && assignedModel
    && reportedModel.toLowerCase() !== assignedModel.toLowerCase(),
  );
  return {
    assignedProvider,
    assignedModel,
    assignedThinkingLevel,
    assignedLabel,
    hasExplicitRoute,
    reportedModel,
    modelDiffers,
  };
}

export function hasIncompleteChildReport(task: Pick<SubAgentTask, "reason" | "errorCode">) {
  return task.errorCode === "native_incomplete_reply_limit" || task.reason === "native_incomplete_reply_limit";
}

export function subAgentTaskIssueText(task: Pick<SubAgentTask, "status" | "errorCode" | "error" | "resultUnavailable" | "reason" | "summary" | "parentContinuationStatus">): string {
  if (task.resultUnavailable) return i18n.t("subagent.resultUnavailable");
  if (task.status === "cancelled") return i18n.t("subagent.errors.sub_agent_task_cancelled");
  if (task.status === "interrupted") return displaySubAgentStatus(task.status);
  // Old child summaries mirror the runtime's private retry message. The full turn owns its public checks.
  if (hasIncompleteChildReport(task)) return i18n.t("chat.runtimeTerminal.incompleteReplyLimit");
  if (task.errorCode === "sub_agent_task_timeout") return i18n.t("subagent.errors.sub_agent_task_timeout");
  const missingInput = task.error?.match(/^(?:RuntimeError: )?[a-z_]+ requires (params\.[a-zA-Z_]+)\.$/);
  const detail = missingInput ? i18n.t("subagent.errors.missingInput", { field: missingInput[1] })
    : task.errorCode && task.errorCode !== "sub_agent_task_failed" && (legacyHttpStatus(task.error) || task.error?.split(/\r?\n| at VRCForge\./, 1)[0]?.trim());
  const pending = task.reason === "write_readback_pending";
  if (pending || task.status === "failed" || detail) {
    const issue = pending ? i18n.t("agent.timeline.writePending")
      : detail || (task.summary !== task.error && task.summary) || i18n.t("subagent.errors.sub_agent_task_failed");
    const report = pending && task.summary !== task.error && task.summary?.split(/\r?\n/, 1)[0];
    return [issue, pending && task.errorCode !== task.reason && detail, report,
      task.parentContinuationStatus === "delivered" && i18n.t("agent.timeline.delivered")].filter(Boolean).join(" · ");
  }
  return "";
}
