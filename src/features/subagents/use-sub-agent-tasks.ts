import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { SubAgentTimelineCache } from "../../components/subagents/sub-agent-conversation";
import {
  ApiError, cancelSubAgent, fetchSubAgent, fetchSubAgents, mergeSubAgent, resumeSubAgent,
  retrySubAgent, type SubAgentTask, type SubAgentTaskList,
} from "../../lib/api";
import type { useChatSessions } from "../../hooks/use-chat-sessions";
import { isParentDeliveryPending } from "../../lib/subagent-merge";
import { combineSubAgentLists, latestSubAgentTask, reconcileSelectedSubAgent, reconcileSubAgentList, subAgentListEntry, updateSubAgentList } from "../../lib/subagent-state";

export function isRunningChildOf(task: SubAgentTask, chatId: string, sessionId: string): boolean {
  return ["queued", "running", "cancelling"].includes(task.status)
    && (task.parentChatId === chatId || (Boolean(sessionId) && task.parentSessionId === sessionId));
}

type TaskInputs = Pick<ReturnType<typeof useChatSessions>, "loadChatOwner"> & {
  endpoint: string;
  runtimeConnected: boolean;
  isCurrentEndpoint: (endpoint: string) => boolean;
  subAgentParentChatId: string;
  developerOptionsEnabled: boolean;
  smokeMode: boolean;
  initialSubAgentTask: SubAgentTask | null;
  setActiveView: (view: "chat") => void;
  setError: (message: string) => void;
  setSelectedSubAgentPanelOpen: (open: boolean) => void;
  loadedChatCount: number;
  deliver: (tasks: SubAgentTask[], onAcknowledged: (task: SubAgentTask) => void) => Promise<"owner" | "delivery" | undefined>;
};

export function useSubAgentTasks({
  endpoint, runtimeConnected, isCurrentEndpoint, subAgentParentChatId,
  developerOptionsEnabled, smokeMode, initialSubAgentTask,
  setActiveView, setError, setSelectedSubAgentPanelOpen, loadedChatCount, deliver,
  loadChatOwner,
}: TaskInputs) {
  const { t } = useTranslation();
  const [subAgentList, setSubAgentList] = useState<SubAgentTaskList | null>(() =>
    initialSubAgentTask
      ? {
          ok: true,
          schema: "vrcforge.sub_agent_tasks.v1",
          tasks: [subAgentListEntry(initialSubAgentTask)],
          count: 1,
          roles: [
            {
              id: "selected_context_review",
              title: "Selected context review",
              description: "Open a scoped read-only sub-agent thread from selected chat text.",
              toolProfile: "read-only",
              readOnly: true,
            },
          ],
          maxConcurrent: 5,
          runningCount: 0,
        }
      : null,
  );
  const [subAgentError, setSubAgentError] = useState("");
  const [subAgentListRead, setSubAgentListRead] = useState<{ parentChatId: string; error: string } | null>(null);
  const [selectedSubAgent, setSelectedSubAgent] = useState<SubAgentTask | null>(() => initialSubAgentTask);
  const [subAgentActionBusyTaskIds, setSubAgentActionBusyTaskIds] = useState<Set<string>>(() => new Set());
  const subAgentTasksRef = useRef<SubAgentTask[]>([]);
  const listRead = useRef<{ endpoint: string; parentChatId: string; refresh: boolean } | null>(null);
  const subAgentParentChatRef = useRef("");
  const subAgentActionBusyRef = useRef(new Set<string>());
  const subAgentInspectRequestRef = useRef(0);
  const subAgentSelectionIntentRef = useRef(initialSubAgentTask?.id || "");
  const subAgentTasks = useMemo(() => subAgentList?.tasks ?? [], [subAgentList]);
  subAgentTasksRef.current = subAgentTasks;
  subAgentParentChatRef.current = subAgentParentChatId;
  const activeSubAgentTasks = useMemo(() => {
    return subAgentParentChatId ? subAgentTasks.filter((task) => task.parentChatId === subAgentParentChatId) : [];
  }, [subAgentParentChatId, subAgentTasks]);
  const scopeRead = subAgentListRead?.parentChatId === subAgentParentChatId ? subAgentListRead : null;
  const subAgentListError = scopeRead?.error || "";
  const loadingSubAgents = runtimeConnected && Boolean(subAgentParentChatId) && !scopeRead && !activeSubAgentTasks.length;
  const subAgentTimelineCache = useMemo<SubAgentTimelineCache>(() => new Map(), [endpoint, subAgentParentChatId]);
  const hasRunningSubAgents = subAgentTasks.some((task) =>
    ["queued", "running", "cancelling"].includes(task.status) || isParentDeliveryPending(task));

  function resetSubAgents() {
    setSubAgentList(null);
    setSubAgentListRead(null);
    setSubAgentError("");
    setSelectedSubAgent(null);
    setSelectedSubAgentPanelOpen(false);
    subAgentSelectionIntentRef.current = "";
  }

  function applyTask(task: SubAgentTask) {
    setSubAgentList((current) => updateSubAgentList(current, task));
    setSelectedSubAgent((current) => current?.id === task.id ? latestSubAgentTask(current, task) : current);
  }

  useEffect(() => {
    setSubAgentError("");
  }, [subAgentParentChatId]);

  useEffect(() => {
    if (!runtimeConnected) {
      setSubAgentList(null);
      setSubAgentListRead(null);
      return;
    }
    void loadSubAgents(false);
    return () => { listRead.current = null; };
  }, [runtimeConnected, endpoint, subAgentParentChatId]);

  useEffect(() => {
    if (!smokeMode && selectedSubAgent?.parentChatId !== subAgentParentChatId) {
      setSelectedSubAgent(null);
      subAgentSelectionIntentRef.current = "";
      setSelectedSubAgentPanelOpen(false);
    }
  }, [subAgentParentChatId, smokeMode]);

  useEffect(() => {
    if (!runtimeConnected || !hasRunningSubAgents) {
      return;
    }
    const timer = window.setInterval(() => {
      if (!listRead.current) void loadSubAgents(false);
    }, 1500);
    return () => window.clearInterval(timer);
  }, [runtimeConnected, endpoint, hasRunningSubAgents]);

  useEffect(() => {
    if (!runtimeConnected || !subAgentList?.tasks.length || !loadedChatCount) {
      return;
    }
    const tasks = subAgentList.tasks;
    let stopped = false;
    let timer: number | undefined;
    async function attempt() {
      const retry = await deliver(tasks, applyTask);
      if (stopped || !retry) return;
      // A missing owner can reappear after chat restore. Retry locally without reading the whole task table.
      timer = window.setTimeout(attempt, retry === "owner" ? 30000 : 1500);
    }
    void attempt();
    return () => { stopped = true; window.clearTimeout(timer); };
  }, [runtimeConnected, endpoint, subAgentList, loadedChatCount]);

  async function loadSubAgents(includeEvents = false) {
    if (!runtimeConnected && !includeEvents) {
      return;
    }
    const parentChatId = subAgentParentChatRef.current;
    if (listRead.current?.endpoint === endpoint && listRead.current.parentChatId === parentChatId) {
      listRead.current.refresh = true;
      return;
    }
    const read = { endpoint, parentChatId, refresh: false };
    listRead.current = read;
    const sameScope = () => isCurrentEndpoint(endpoint) && parentChatId === subAgentParentChatRef.current;
    try {
      const [global, scoped] = await Promise.allSettled([
        fetchSubAgents(endpoint, true),
        parentChatId ? fetchSubAgents(endpoint, true, parentChatId) : null,
      ]);
      if (listRead.current !== read || !sameScope()) return;
      if (global.status === "rejected") throw global.reason;
      if (scoped.status === "rejected") throw scoped.reason;
      const payload = scoped.value ? combineSubAgentLists(global.value, scoped.value) : global.value;
      setSubAgentList((current) => reconcileSubAgentList(current, payload));
      setSelectedSubAgent((current) => reconcileSelectedSubAgent(current, payload.tasks));
      setSubAgentListRead({ parentChatId, error: "" });
    } catch (cause) {
      if (listRead.current !== read || !sameScope()) return;
      setSubAgentListRead({ parentChatId, error: subAgentActionMessage("list", cause) });
    } finally {
      if (listRead.current === read) {
        listRead.current = null;
        if (read.refresh && sameScope()) void loadSubAgents(true);
      }
    }
  }

  function beginSubAgentAction(taskId: string): boolean {
    if (subAgentActionBusyRef.current.has(taskId)) {
      return false;
    }
    setSubAgentError("");
    subAgentActionBusyRef.current.add(taskId);
    setSubAgentActionBusyTaskIds(new Set(subAgentActionBusyRef.current));
    return true;
  }

  function endSubAgentAction(taskId: string) {
    subAgentActionBusyRef.current.delete(taskId);
    setSubAgentActionBusyTaskIds(new Set(subAgentActionBusyRef.current));
  }

  async function cancelSubAgentTask(taskId: string) {
    if (!beginSubAgentAction(taskId)) {
      return;
    }
    try {
      const payload = await cancelSubAgent(endpoint, taskId);
      applyTask(payload.task);
      await refreshSelectedSubAgentTask(taskId, "if-current");
    } catch (cause) {
      reportSubAgentActionError("cancel", cause, subAgentParentChatId);
    } finally {
      endSubAgentAction(taskId);
    }
  }

  async function resumeSubAgentTask(taskId: string, question: string): Promise<boolean> {
    if (!beginSubAgentAction(taskId)) {
      return false;
    }
    const selectionIntentAtStart = subAgentSelectionIntentRef.current;
    try {
      const payload = await resumeSubAgent(endpoint, taskId, { task: question });
      setSubAgentList((current) => updateSubAgentList(current, payload.task));
      if (
        selectionIntentAtStart !== taskId
        || subAgentSelectionIntentRef.current !== selectionIntentAtStart
      ) {
        return true;
      }
      setSelectedSubAgent((current) => latestSubAgentTask(current, payload.task));
      subAgentSelectionIntentRef.current = payload.task.id;
      await refreshSelectedSubAgentTask(payload.task.id, "if-current");
      return true;
    } catch (cause) {
      reportSubAgentActionError("followUp", cause, subAgentParentChatId);
      return false;
    } finally {
      endSubAgentAction(taskId);
    }
  }

  async function refreshSelectedSubAgentTask(taskId: string, mode: "select" | "if-current" = "select") {
    const requestId = mode === "select" ? ++subAgentInspectRequestRef.current : subAgentInspectRequestRef.current;
    if (mode === "select") {
      subAgentSelectionIntentRef.current = taskId;
    }
    const parentChatId = subAgentParentChatRef.current;
    const isCurrent = () => isCurrentEndpoint(endpoint) && parentChatId === subAgentParentChatRef.current
      && requestId === subAgentInspectRequestRef.current
      && subAgentSelectionIntentRef.current === taskId;
    try {
      const payload = await fetchSubAgent(endpoint, taskId);
      if (!isCurrent()) return;
      if (payload.task.parentChatId !== parentChatId) {
        setSubAgentError(t("subagent.actionErrors.taskUnavailable"));
        return;
      }
      setSubAgentList((current) => updateSubAgentList(current, payload.task));
      setSelectedSubAgent((current) => latestSubAgentTask(current, payload.task));
    } catch (cause) {
      if (isCurrent()) reportSubAgentActionError("detail", cause, subAgentParentChatId);
    }
  }

  async function inspectSubAgentTask(taskId: string) {
    const task = activeSubAgentTasks.find((item) => item.id === taskId);
    setSelectedSubAgent((current) => task ? latestSubAgentTask(current, task) : null);
    setSubAgentError("");
    setSelectedSubAgentPanelOpen(true);
    if (task?.childSessionId || task?.resultAvailable) {
      // The open conversation reads the selected turn and earlier replies together.
      subAgentSelectionIntentRef.current = taskId;
      ++subAgentInspectRequestRef.current;
      return;
    }
    await refreshSelectedSubAgentTask(taskId);
  }

  function subAgentActionMessage(
    action: "start" | "list" | "detail" | "cancel" | "followUp" | "adopt" | "dismiss" | "selection" | "disconnected" | "parentUnavailable",
    cause?: unknown,
  ) {
    if (developerOptionsEnabled && cause !== undefined) console.warn(`Sub-agent action failed: ${action}`, cause);
    if (cause instanceof ApiError) {
      if (cause.status === 409) return t("subagent.actionErrors.stateChanged");
      if (cause.status === 404 && (action === "detail" || action === "cancel" || action === "adopt" || action === "dismiss")) {
        return t("subagent.actionErrors.taskUnavailable");
      }
    }
    return t(`subagent.actionErrors.${action}`);
  }

  function reportSubAgentActionError(
    action: Parameters<typeof subAgentActionMessage>[0], cause: unknown, parentChatId: string, showInChat = false,
  ) {
    if (parentChatId === subAgentParentChatRef.current) {
      const message = subAgentActionMessage(action, cause);
      if (showInChat) setError(message);
      setSubAgentError(message);
    }
  }

  async function mergeSubAgentTask(task: SubAgentTask, decision: "adopted" | "dismissed") {
    if (!beginSubAgentAction(task.id)) {
      return;
    }
    try {
      if (!task.parentChatId || !(await loadChatOwner(task.parentChatId))) {
        reportSubAgentActionError("parentUnavailable", undefined, subAgentParentChatId);
        return;
      }
      const latest = await fetchSubAgent(endpoint, task.id);
      const payload = await mergeSubAgent(endpoint, task.id, {
        decision,
        chatId: latest.task.parentChatId || task.parentChatId,
        expectedRevision: latest.task.revision,
      });
      applyTask(payload.task);
      await deliver([payload.task], applyTask);
      await loadSubAgents(true);
      await refreshSelectedSubAgentTask(payload.task.id, "if-current");
      setActiveView("chat");
    } catch (cause) {
      reportSubAgentActionError(decision === "adopted" ? "adopt" : "dismiss", cause, subAgentParentChatId);
      void loadSubAgents(false);
    } finally {
      endSubAgentAction(task.id);
    }
  }

  async function retrySubAgentTask(taskId: string) {
    if (!beginSubAgentAction(taskId)) return;
    try {
      const { task } = await retrySubAgent(endpoint, taskId);
      if (!isCurrentEndpoint(endpoint)) return;
      setSubAgentList((current) => updateSubAgentList(current, task));
      if (subAgentSelectionIntentRef.current === taskId && task.parentChatId === subAgentParentChatRef.current) {
        subAgentSelectionIntentRef.current = task.id;
        setSelectedSubAgent(task);
      }
    } catch (cause) {
      reportSubAgentActionError("start", cause, subAgentParentChatId);
    } finally {
      endSubAgentAction(taskId);
    }
  }

  const error = subAgentError || subAgentListError;
  return {
    subAgentTasks, activeSubAgentTasks, resetSubAgents, loadSubAgents, inspectSubAgentTask,
    creation: {
      beginCreation(entry: "delegate" | "selection") {
        setActiveView("chat");
        if (entry === "delegate") setError("");
        else setSelectedSubAgentPanelOpen(true);
        setSubAgentError("");
      },
      async taskCreated(task: SubAgentTask, parentChatId: string, entry: "delegate" | "selection") {
        if (subAgentParentChatRef.current === parentChatId) {
          subAgentSelectionIntentRef.current = task.id;
          setSelectedSubAgent((current) => latestSubAgentTask(current, task));
          if (entry === "delegate") setSelectedSubAgentPanelOpen(true);
        }
        setSubAgentList((current) => updateSubAgentList(current, task));
        if (entry === "selection") await deliver([task], applyTask);
        void loadSubAgents(false);
      },
      reportSubAgentActionError,
    },
    hasRunningChild: (chatId: string, sessionId: string) => subAgentTasksRef.current.some(
      (task) => isRunningChildOf(task, chatId, sessionId)),
    hasPendingChildDelivery: (sessionId: string) => subAgentTasksRef.current.some(
      (task) => task.parentSessionId === sessionId && isParentDeliveryPending(task)),
    refreshListOnOpen: () => { if (subAgentListError) void loadSubAgents(true); },
    sidebar: {
      tasks: activeSubAgentTasks, loading: loadingSubAgents, error, timelineCache: subAgentTimelineCache,
      roles: subAgentList?.roles || [],
      selected: activeSubAgentTasks.some((task) => task.id === selectedSubAgent?.id) ? selectedSubAgent : null,
      onSelect: inspectSubAgentTask, onCancel: cancelSubAgentTask, onResume: resumeSubAgentTask,
      onMerge: mergeSubAgentTask, onRetry: retrySubAgentTask, busyTaskIds: subAgentActionBusyTaskIds,
    },
  };
}
