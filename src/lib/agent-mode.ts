import type { AgentMode, SubAgentRoute } from "./api/types";

export const AGENT_MODES: ReadonlyArray<{
  value: AgentMode;
  labelKey: string;
  descriptionKey: string;
}> = [
  { value: "execute", labelKey: "composerAction.modeExecute", descriptionKey: "composerAction.modeExecuteDesc" },
  { value: "plan", labelKey: "composerAction.modePlan", descriptionKey: "composerAction.modePlanDesc" },
  { value: "orchestrator", labelKey: "composerAction.modeOrchestrator", descriptionKey: "composerAction.modeOrchestratorDesc" },
];

export const SUB_AGENT_PROVIDERS: ReadonlyArray<{ value: string; label: string; labelKey?: string }> = [
  { value: "gemini", label: "Google AI Studio" },
  { value: "anthropic", label: "Anthropic" },
  { value: "openai", label: "OpenAI" },
  { value: "deepseek", label: "DeepSeek" },
  { value: "openrouter", label: "OpenRouter" },
  { value: "ollama", label: "Ollama" },
  { value: "vertexai", label: "Vertex AI" },
  { value: "custom", label: "Custom", labelKey: "provider.customEndpoint" },
  { value: "chatgpt", label: "ChatGPT" },
];

export function resolveAgentMode(agentMode?: AgentMode, planMode?: boolean): AgentMode {
  if (agentMode === "execute" || agentMode === "plan" || agentMode === "orchestrator") {
    return agentMode;
  }
  return planMode ? "plan" : "execute";
}

export function normalizeSubAgentRoute(route?: SubAgentRoute | null): SubAgentRoute | undefined {
  if (!route) return undefined;
  const provider = typeof route.provider === "string" ? route.provider.trim() : "";
  const model = typeof route.model === "string" ? route.model.trim() : "";
  const thinkingLevel = typeof route.thinkingLevel === "string" ? route.thinkingLevel.trim() : "";
  if (!provider && !model && !thinkingLevel) return undefined;
  return {
    ...(provider ? { provider } : {}),
    ...(model ? { model } : {}),
    ...(thinkingLevel ? { thinkingLevel } : {}),
  };
}

export function sameSubAgentRoute(left?: SubAgentRoute, right?: SubAgentRoute): boolean {
  const a = normalizeSubAgentRoute(left);
  const b = normalizeSubAgentRoute(right);
  return a?.provider === b?.provider && a?.model === b?.model && a?.thinkingLevel === b?.thinkingLevel;
}
