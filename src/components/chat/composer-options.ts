import { updateApiConfig } from "../../lib/api";
import type { AppBootstrap, AgentMode, ProviderModelInfo, SubAgentRoute } from "../../lib/api";
import { catalogReasoningOptions } from "../../lib/provider-protocol-options";
import type { ChatThread } from "../../lib/chat-types";
import { normalizeSubAgentRoute, resolveAgentMode } from "../../lib/agent-mode";
import { projectKey, shortPath } from "../../lib/project-path";
import type { ProviderSnapshot } from "../../features/providers/use-provider-settings";

type ModePatch = Pick<ChatThread, "agentMode" | "planMode"> | Pick<ChatThread, "subAgentRoute">;

export function composerModes(chat: Pick<ChatThread, "agentMode" | "planMode" | "subAgentRoute"> | null,
  apply: (patch: ModePatch) => void) {
  const agentMode = resolveAgentMode(chat?.agentMode, chat?.planMode);
  const onAgentModeChange = (mode: AgentMode) => apply({ agentMode: mode, planMode: mode === "plan" });
  return {
    agentMode, planMode: agentMode === "plan", subAgentRoute: chat?.subAgentRoute,
    onAgentModeChange,
    onPlanModeChange: (enabled: boolean) => onAgentModeChange(enabled ? "plan" : "execute"),
    onSubAgentRouteChange: (route?: SubAgentRoute) => apply({ subAgentRoute: normalizeSubAgentRoute(route) }),
  };
}

export function composerProvider(endpoint: string, { provider, model }: ProviderSnapshot,
  config: AppBootstrap["apiConfig"] | undefined, refresh: (endpoint: string) => Promise<void>,
  currentModelInfo?: ProviderModelInfo) {
  return {
    model, mainProvider: provider, savedProviderBaseUrls: config?.savedProviderBaseUrls,
    savedCustomApiType: config?.savedCustomApiType,
    subAgentRouteEndpoint: endpoint,
    providerReasoningEndpoint: provider === "chatgpt" ? endpoint : undefined,
    apiReasoning: provider !== "chatgpt" && config?.configured && model ? {
      efforts: catalogReasoningOptions(currentModelInfo?.id === model ? currentModelInfo : undefined) ?? config.reasoningEfforts ?? [],
      disabled: Boolean(config.runtimeLocked),
      save: async (level: string) => {
        await updateApiConfig(endpoint, {
          provider, model, api_key: "", base_url: config.base_url,
          api_type: config.api_type || config.apiType || "auto",
          thinking_level: level === "default" ? "" : level,
        });
        await refresh(endpoint);
      },
    } : undefined,
    providerReasoningCredentialFingerprint: config?.credentialFingerprint,
    providerReasoningLevel: config?.thinking_level || "",
    onProviderReasoningActivated: () => refresh(endpoint),
  };
}

export function composerProjects(projects: readonly { path?: string; name?: string }[]) {
  return projects.map(project => ({ key: projectKey(project), name: project.name || shortPath(project.path || "") }));
}
