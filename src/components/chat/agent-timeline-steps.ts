import type { AgentRuntimeResponse } from "../../lib/api";
import { isStepKindAnswer, isToolDirectoryInvocation, type TimelineInvocation } from "../../lib/chat-timeline-presentation";

type AgentTimelineStep = NonNullable<AgentRuntimeResponse["steps"]>[number] & {
  historical?: boolean;
  arguments?: unknown;
  input?: unknown;
  params?: unknown;
  paramsSummary?: unknown;
  error?: string;
};

export type OrderedAgentStep = {
  step: AgentTimelineStep;
  sourceIndex: number;
  normalizedKind: string;
};

export function normalizeAgentSteps(steps: AgentRuntimeResponse["steps"]): OrderedAgentStep[] {
  return (steps || [])
    .map((step, sourceIndex) => ({ step: step as AgentTimelineStep, sourceIndex,
      normalizedKind: normalizeAgentStepKind(step.kind || "", step.tool) }))
    .filter(({ step }) => step.historical !== true)
    .sort((left, right) => {
      const leftIndex = typeof left.step.index === "number" ? left.step.index : Number.MAX_SAFE_INTEGER;
      const rightIndex = typeof right.step.index === "number" ? right.step.index : Number.MAX_SAFE_INTEGER;
      if (leftIndex !== rightIndex) return leftIndex - rightIndex;
      return left.sourceIndex - right.sourceIndex;
    });
}

export function normalizeAgentStepKind(kind: string, tool = ""): string {
  const normalizedKind = kind.toLowerCase();
  const normalizedTool = tool.toLowerCase();
  if (isStepKindAnswer(kind)) return "assistant";
  if (normalizedKind.includes("reason") || normalizedKind.includes("think")) return "reasoning";
  if (normalizedKind.includes("vision") || normalizedTool.includes("vision")) return "vision";
  if (normalizedKind.includes("approval")) return "approval";
  if (normalizedKind.includes("write")) return "write";
  if (normalizedKind.includes("result")) return "result";
  if (normalizedKind.includes("error")) return "shellError";
  if (normalizedKind.includes("shell") || normalizedTool.includes("shell")) return "shell";
  if (normalizedKind.includes("skill") || normalizedKind.includes("tool")) return "skill";
  if (normalizedKind.includes("plan") || normalizedKind.includes("next")) return "plan";
  return normalizedKind || "unknown";
}

export function isStepKindError(kind?: string): boolean {
  return (kind || "").toLowerCase().includes("error");
}

/** Legacy steps with a locator use the same detail reader as durable invocations. */
export function stepInvocation({ step, sourceIndex, normalizedKind }: OrderedAgentStep): TimelineInvocation | undefined {
  if (!(step.detailRef && !["assistant", "approval", "plan"].includes(normalizedKind))
    && !isToolDirectoryInvocation(step.tool || "")) return;
  return {
    id: `${normalizedKind}-${sourceIndex}`, kind: normalizedKind === "shell" ? "command" : normalizedKind === "write" ? "file_edit" : "tool",
    label: step.tool || step.kind || "Tool", status: step.status || "", summary: step.summary || "",
    startedAt: "", completedAt: "", detailRef: step.detailRef,
  };
}
