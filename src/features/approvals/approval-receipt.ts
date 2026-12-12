import type { AgentApprovalExecution } from "../../lib/api/types";
import { fetchAgentApprovals } from "../../lib/api/agent-runtime";
import { normalizeProjectPathKey } from "../../lib/project-path";
import { asRecord } from "../../lib/runtime-parsing";

export async function readAppliedApproval(
  endpoint: string,
  approvalId: string,
  scope: { expectedProjectRoot?: string; globalOnly: boolean },
) {
  const latest = await fetchAgentApprovals(endpoint, {
    projectRoot: scope.expectedProjectRoot,
    globalOnly: scope.globalOnly,
  }).catch(() => null);
  if (!latest?.ok) return;
  const approval = latest.approvals.find(item => item.id === approvalId
    && normalizeProjectPathKey(item.projectRoot) === normalizeProjectPathKey(scope.expectedProjectRoot));
  return approval?.status === "applied" ? approval : undefined;
}

// An applied recovery confirms an operation, never completion of the parent task.
export function recoveryEffects(fallbackTool: string, receipt?: AgentApprovalExecution) {
  const execution = asRecord(receipt);
  const nested = asRecord(execution?.approval);
  const tool = (typeof execution?.targetTool === "string" && execution.targetTool)
    || (typeof nested?.targetTool === "string" && nested.targetTool)
    || fallbackTool;
  return {
    history: tool === "vrcforge_repair_project_chat_store"
      && ["applied", "done", "executed"].includes(receipt?.status ?? ""),
    checkpoints: tool === "vrcforge_restore_checkpoint"
      || tool === "vrcforge_resolve_interrupted_apply_recovery"
      || Array.isArray(asRecord(execution?.result)?.resolvedApplyRecoveries),
  };
}
