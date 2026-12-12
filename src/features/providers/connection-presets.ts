// Presets are editor choices. Only the concrete Custom URL and protocol cross HTTP/IPC.
export const connectionPresets = [
  { value: "azure", label: "Azure OpenAI v1", baseUrl: "https://{resource}.openai.azure.com/openai/v1" },
  { value: "xai", label: "xAI", baseUrl: "https://api.x.ai/v1" },
  { value: "qwen", label: "Qwen / Alibaba Cloud Bailian", baseUrl: "https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1" },
  { value: "moonshot", label: "Kimi / Moonshot (CN)", baseUrl: "https://api.moonshot.cn/v1" },
  { value: "glm", label: "GLM / Zhipu AI (CN)", baseUrl: "https://open.bigmodel.cn/api/paas/v4" },
  { value: "groq", label: "Groq", baseUrl: "https://api.groq.com/openai/v1" },
];

export function providerChoice(provider: string, baseUrl: string) {
  if (provider !== "custom") return provider;
  const url = baseUrl.trim().replace(/\/$/, "");
  if (/^https:\/\/[\w-]+\.(openai\.azure\.com|services\.ai\.azure\.com)\/openai\/v1$/.test(url)) return "azure";
  if (/^https:\/\/[\w-]+\.[\w-]+\.maas\.aliyuncs\.com\/compatible-mode\/v1$/.test(url)) return "qwen";
  return connectionPresets.find((item) => item.baseUrl === url)?.value ?? provider;
}

export function providerDraft(choice: string, savedUrl?: string) {
  const preset = connectionPresets.find((item) => item.value === choice);
  if (!preset) return { provider: choice };
  return {
    provider: "custom",
    baseUrl: savedUrl && providerChoice("custom", savedUrl) === choice ? savedUrl : preset.baseUrl,
    apiType: "chat_completions" as const,
    model: "",
  };
}
