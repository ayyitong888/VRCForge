import { createSubAgent, type SubAgentTask } from "../../lib/api";
import { pickSubAgentName } from "../../lib/subagent-state";
import type { useChatSessions } from "../../hooks/use-chat-sessions";

type Entry = "delegate" | "selection";
type CreationInputs = Pick<ReturnType<typeof useChatSessions>,
  "ensureActiveChat" | "getChatById" | "updateChat" | "touchChat" | "persistChatsNow"> & {
  activeChatId: string;
  endpoint: string;
  runtimeConnected: boolean;
  startRuntime: () => Promise<string | null>;
  workspaceProjectPath: string;
  outfitPackagePath: string;
  beginCreation: (entry: Entry) => void;
  taskCreated: (task: SubAgentTask, parentChatId: string, entry: Entry) => Promise<void>;
  reportSubAgentActionError: (action: "start" | "selection" | "disconnected", cause: unknown,
    parentChatId: string, showInChat?: boolean) => void;
};

export function subAgentCreation({
  activeChatId, endpoint, runtimeConnected, startRuntime, workspaceProjectPath, outfitPackagePath,
  ensureActiveChat, getChatById, updateChat, touchChat, persistChatsNow,
  beginCreation, taskCreated, reportSubAgentActionError,
}: CreationInputs) {
  async function startSubAgentTask(
    roleOverride?: string,
    taskOverride?: string,
    toolName?: string,
    skillArguments?: string,
    selectedMaterials: Array<Record<string, unknown>> = [],
    parentChatId = ensureActiveChat(),
  ) {
    const agentName = pickSubAgentName();
    const projectPath = workspaceProjectPath;
    const hasPackage = outfitPackagePath.trim().length > 0;
    const role = roleOverride || "llm_readonly";
    const defaultTask =
      role === "skill_delegate"
        ? `Run the delegated skill ${toolName || ""} and report its output.`.trim()
        : role === "outfit_import_plan_review"
          ? "Inspect the selected outfit package and return a supervised import plan summary."
          : role === "validation_triage"
            ? "Run read-only validation triage and summarize findings."
            : hasPackage
            ? `Inspect the outfit package ${outfitPackagePath.trim()} and return a supervised import plan summary.`
            : "Review the local Unity project index and summarize changed scanner families.";
    const task = taskOverride?.trim() || defaultTask;
    beginCreation("delegate");
    try {
      updateChat(parentChatId, (chat) => touchChat({ ...chat, title: chat.title || task }));
      let targetEndpoint = endpoint;
      if (!runtimeConnected) {
        const readyEndpoint = await startRuntime();
        if (!readyEndpoint) {
          reportSubAgentActionError("disconnected", undefined, parentChatId, true);
          return false;
        }
        targetEndpoint = readyEndpoint;
      }
      await persistChatsNow(parentChatId);
      const parentChat = getChatById(parentChatId);
      const payload = await createSubAgent(targetEndpoint, {
        role,
        task,
        displayName: agentName,
        parentChatId,
        parentSessionId: parentChat?.sessionId || "",
        projectPath: parentChat?.projectPath || projectPath,
        ...(selectedMaterials.length ? { selectedMaterials } : {}),
        params: {
          projectPath,
          packagePath: outfitPackagePath.trim(),
          ...(toolName ? { toolName } : {}),
          ...(skillArguments?.trim() ? { skillArguments: skillArguments.trim() } : {}),
        },
      });
      if (!payload.ok || !payload.task) throw new Error("Sub-agent creation returned no accepted task.");
      await taskCreated(payload.task, parentChatId, "delegate");
      return true;
    } catch (cause) {
      reportSubAgentActionError("start", cause, parentChatId, true);
      return false;
    }
  }

  async function openSelectionInSubAgent(text: string) {
    const selectedText = text.trim();
    if (!selectedText) {
      return;
    }
    const projectPath = workspaceProjectPath;
    const agentName = pickSubAgentName();
    beginCreation("selection");
    let parentChatId = activeChatId;
    try {
      let targetEndpoint = endpoint;
      if (!runtimeConnected) {
        const readyEndpoint = await startRuntime();
        if (!readyEndpoint) {
          reportSubAgentActionError("disconnected", undefined, parentChatId);
          return;
        }
        targetEndpoint = readyEndpoint;
      }
      parentChatId = ensureActiveChat();
      updateChat(parentChatId, (chat) => touchChat({
        ...chat,
        title: chat.title || selectedText.slice(0, 80),
      }));
      await persistChatsNow(parentChatId);
      const parentChat = getChatById(parentChatId);
      const payload = await createSubAgent(targetEndpoint, {
        role: "llm_readonly",
        task: "Review the selected conversation excerpt in a scoped sub-agent thread.",
        selectedMaterials: [{ content: { text: selectedText } }],
        displayName: agentName,
        parentChatId,
        parentSessionId: parentChat?.sessionId || "",
        projectPath: parentChat?.projectPath || projectPath,
        params: {
          projectPath,
          source: "selection-menu",
        },
      });
      if (!payload.ok || !payload.task) throw new Error("Sub-agent creation returned no accepted task.");
      await taskCreated(payload.task, parentChatId, "selection");
    } catch (cause) {
      reportSubAgentActionError("selection", cause, parentChatId);
    }
  }

  return { startSubAgentTask, openSelectionInSubAgent };
}
