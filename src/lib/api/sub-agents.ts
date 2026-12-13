import { hasTauriInternals, invokeTauriWithAbort, requestJson } from "./http";
import type { SubAgentRoute, SubAgentCreateRequest } from "./types";

export type SubAgentRole = {
  id: string;
  title: string;
  description?: string;
  toolProfile?: string;
  readOnly?: boolean;
};

export type SubAgentTask = {
  schema?: string;
  id: string;
  role: string;
  displayName: string;
  task: string;
  taskSource?: "parent_agent" | "retry" | "user";
  parentChatId?: string;
  parentSessionId?: string;
  parentTurnId?: string;
  parentClientTurnId?: string;
  dispatchBatchId?: string;
  parentModel?: string;
  handler?: string;
  projectPath?: string;
  provider?: string;
  model?: string;
  reportedModel?: string;
  thinkingLevel?: string;
  providerRoute?: SubAgentRoute;
  toolProfile?: string;
  status: "queued" | "running" | "cancelling" | "completed" | "paused" | "failed" | "cancelled" | "interrupted" | string;
  createdAt?: string;
  startedAt?: string;
  stoppedAt?: string;
  updatedAt?: string;
  cancelRequested?: boolean;
  summary?: string;
  error?: string;
  errorCode?: string;
  reason?: string;
  eventCount?: number;
  revision?: number;
  retryOf?: string;
  handoffStatus?: "handoff_pending" | "materialized" | "adopted" | "dismissed" | string;
  handoffAt?: string;
  mergedAt?: string;
  mergedChatId?: string;
  mergeDecision?: "adopted" | "dismissed" | string;
  parentContinuationStatus?: "pending" | "dispatching" | "delivered" | "interrupted" | string;
  resumeOf?: string;
  childSessionId?: string;
  canResume?: boolean;
  resultAvailable?: boolean;
  resultUnavailable?: boolean;
  result?: Record<string, unknown> | null;
  paramsSummary?: Record<string, unknown>;
  events?: Array<{
    provider?: string;
    model?: string;
    providerRoute?: SubAgentRoute;
    parentTurnId?: string;
    parentClientTurnId?: string;
    timestamp?: string;
    taskId?: string;
    event?: string;
    revision?: number;
    data?: Record<string, unknown>;
    task?: Record<string, unknown>;
  }>;
};

export type SubAgentTaskList = {
  ok: boolean;
  schema: string;
  tasks: SubAgentTask[];
  count: number;
  roles?: SubAgentRole[];
  maxConcurrent?: number;
  runningCount?: number;
};

export async function fetchSubAgents(
  endpoint: string, includeEvents = false, parentChatId?: string,
): Promise<SubAgentTaskList> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<SubAgentTaskList>("fetch_sub_agents", {
      request: { includeEvents, parentChatId, timeoutMs: 30000 },
    });
  }
  const query = new URLSearchParams();
  if (includeEvents) query.set("includeEvents", "true");
  if (parentChatId) query.set("parentChatId", parentChatId);
  return requestJson<SubAgentTaskList>(`${endpoint}/api/app/sub-agents${query.size ? `?${query}` : ""}`);
}

export async function createSubAgent(
  endpoint: string,
  request: SubAgentCreateRequest,
): Promise<{ ok: boolean; task: SubAgentTask }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("create_sub_agent", {
      request: { body: request, timeoutMs: 60000 },
    });
  }
  return requestJson(`${endpoint}/api/app/sub-agents`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
  });
}

export async function fetchSubAgent(endpoint: string, taskId: string, signal?: AbortSignal): Promise<{ ok: boolean; task: SubAgentTask }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("fetch_sub_agent", {
      request: { id: taskId, body: {}, timeoutMs: 30000 },
    }, signal);
  }
  return requestJson(`${endpoint}/api/app/sub-agents/${encodeURIComponent(taskId)}`, { signal });
}

export async function cancelSubAgent(endpoint: string, taskId: string): Promise<{ ok: boolean; task: SubAgentTask }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("cancel_sub_agent", {
      request: { id: taskId, body: {}, timeoutMs: 30000 },
    });
  }
  return requestJson(`${endpoint}/api/app/sub-agents/${encodeURIComponent(taskId)}/cancel`, { method: "POST" });
}

export async function retrySubAgent(endpoint: string, taskId: string): Promise<{ ok: boolean; task: SubAgentTask }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("retry_sub_agent", {
      request: { id: taskId, body: {}, timeoutMs: 30000 },
    });
  }
  return requestJson(`${endpoint}/api/app/sub-agents/${encodeURIComponent(taskId)}/retry`, { method: "POST" });
}

export async function resumeSubAgent(
  endpoint: string,
  taskId: string,
  request: { task: string; displayName?: string },
): Promise<{ ok: boolean; task: SubAgentTask }> {
  const body = { task: request.task, ...(request.displayName ? { displayName: request.displayName } : {}) };
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("resume_sub_agent", {
      request: { id: taskId, body, timeoutMs: 60000 },
    });
  }
  return requestJson(`${endpoint}/api/app/sub-agents/${encodeURIComponent(taskId)}/resume`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export async function mergeSubAgent(
  endpoint: string,
  taskId: string,
  request: { decision: "adopted" | "dismissed"; chatId: string; expectedRevision?: number },
): Promise<{ ok: boolean; task: SubAgentTask; message?: string }> {
  const body = { decision: request.decision, chatId: request.chatId, expectedRevision: request.expectedRevision };
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("merge_sub_agent", {
      request: { id: taskId, body, timeoutMs: 30000 },
    });
  }
  return requestJson(`${endpoint}/api/app/sub-agents/${encodeURIComponent(taskId)}/merge`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export async function acknowledgeSubAgentHandoff(
  endpoint: string,
  taskId: string,
  expectedRevision?: number,
): Promise<{ ok: boolean; task: SubAgentTask; message?: string }> {
  const body = { expectedRevision };
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("acknowledge_sub_agent_handoff", {
      request: { id: taskId, body, timeoutMs: 30000 },
    });
  }
  return requestJson(`${endpoint}/api/app/sub-agents/${encodeURIComponent(taskId)}/handoff-ack`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}
