import type { ProviderApiType, ProviderModelInfo } from "./api";

/** An explicit empty list excludes all grades. Missing metadata uses protocol variants. */
export function catalogReasoningOptions(model?: ProviderModelInfo): string[] | undefined {
  const levels = model?.reasoningEfforts;
  if (levels === undefined) return undefined;
  return model?.reasoningDisabledSupported && !levels.includes("none") ? ["none", ...levels] : levels;
}

export function hasExplicitProviderModel(provider: string, model: string): boolean {
  const modelId = model.trim();
  return Boolean(modelId) && !(provider === "deepseek" && modelId === "deepseek-auto");
}

export function protocolForModelChange(provider: string, model: string, current: ProviderApiType): ProviderApiType {
  const supported = supportedApiTypeOptions(provider, model);
  return supported.includes(current) ? current : supported.find((option) => option !== "auto") ?? "auto";
}

export function supportedApiTypeOptions(provider: string, model: string): ProviderApiType[] {
  if (provider === "chatgpt") return ["auto", "responses"];
  if (provider === "deepseek") {
    if (model.trim() === "deepseek-auto") {
      return ["auto"];
    }
    return model.trim() === "deepseek-flash" || model.trim() === "deepseek-v4-flash" || model.trim() === "deepseek-v4-pro"
      ? ["auto", "responses", "messages", "chat_completions"]
      : ["auto", "chat_completions"];
  }
  if (provider === "custom") {
    return ["auto", "responses", "chat_completions", "messages", "generate_content"];
  }
  if (provider === "openai") {
    return ["auto", "responses", "chat_completions"];
  }
  if (provider === "gemini" || provider === "vertexai") {
    return ["auto", "generate_content"];
  }
  if (provider === "anthropic") {
    return ["auto", "messages"];
  }
  return ["auto", "chat_completions"];
}

