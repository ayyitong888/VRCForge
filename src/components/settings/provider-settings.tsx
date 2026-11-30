import { Card } from "../ui/card";
import { hasExplicitProviderModel, supportedApiTypeOptions } from "../../lib/provider-protocol-options";
import { Check, Eye, Loader2, MessageSquare, RefreshCw } from "lucide-react";
import type { FormEvent, ReactNode } from "react";
import i18n from "../../i18n";
import type { ProviderApiType, ProviderModelInfo, ProviderReasoningVariants } from "../../lib/api";
import { resolveContextLimit } from "../../lib/context-compaction";
import { providerCapabilities, providerNeedsApiKey } from "../../lib/provider-ui";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";
import { InlineAlert } from "../ui/inline-alert";
import { AppSelect } from "../ui/app-select";
import { Checkbox } from "../ui/checkbox";
import { Input } from "../ui/input";
import { Slider } from "../ui/slider";

type ProviderSetupProps = {
  credentialsLocked?: boolean;
  provider: string;
  apiKey: string;
  baseUrl: string;
  model: string;
  apiType: ProviderApiType;
  savedResolvedApiType?: Exclude<ProviderApiType, "auto">;
  contextWindow: string;
  modelCapabilities?: readonly string[];
  capabilitySource?: string;
  /** Backend-resolved reasoning variant; `default` sends no override. */
  thinkingLevel: string;
  reasoningVariants: ProviderReasoningVariants | null;
  saving: boolean;
  models: ProviderModelInfo[];
  loadingModels: boolean;
  modelsError: string;
  testingProvider: string;
  providerTestMessage: string;
  runtimeConnected: boolean;
  keySaved?: boolean;
  providerPickerOnly?: boolean;
  onLoadModels: () => void;
  onTestProvider: (capability: "text" | "structured" | "vision") => void;
  onProviderChange: (value: string) => void;
  onApiKeyChange: (value: string) => void;
  onBaseUrlChange: (value: string) => void;
  onModelChange: (value: string) => void;
  onProtocolAutoNegotiationChange: (enabled: boolean) => void;
  onApiTypeChange: (value: ProviderApiType) => void;
  onContextWindowChange: (value: string) => void;
  onThinkingLevelChange: (value: string) => void;
  onSubmit: (event?: FormEvent) => void;
};

type VisionProfileSetupProps = {
  provider: string;
  apiKey: string;
  baseUrl: string;
  model: string;
  enabled: boolean;
  saving: boolean;
  runtimeConnected: boolean;
  keySaved?: boolean;
  configured?: boolean;
  onProviderChange: (value: string) => void;
  onApiKeyChange: (value: string) => void;
  onBaseUrlChange: (value: string) => void;
  onModelChange: (value: string) => void;
  onEnabledChange: (value: boolean) => void;
  onSubmit: (event?: FormEvent) => void;
  onClear: () => void;
};

const PROVIDERS_REQUIRING_BASE_URL = ["openai", "deepseek", "openrouter", "ollama", "vertexai", "custom"];
export function ProviderSetup({
  credentialsLocked = false,
  provider,
  apiKey,
  baseUrl,
  model,
  apiType,
  savedResolvedApiType,
  contextWindow,
  modelCapabilities,
  capabilitySource,
  thinkingLevel,
  reasoningVariants,
  saving,
  models,
  loadingModels,
  modelsError,
  testingProvider,
  providerTestMessage,
  runtimeConnected,
  keySaved = false,
  providerPickerOnly = false,
  onLoadModels,
  onTestProvider,
  onProviderChange,
  onApiKeyChange,
  onBaseUrlChange,
  onModelChange,
  onProtocolAutoNegotiationChange,
  onApiTypeChange,
  onContextWindowChange,
  onThinkingLevelChange,
  onSubmit,
}: ProviderSetupProps) {
  const requiresBaseUrl = PROVIDERS_REQUIRING_BASE_URL.includes(provider);
  const selectedModelInfo = models.find((item) => item.id === model);
  const catalogEfforts = selectedModelInfo?.reasoningEfforts;
  const catalogChoices = catalogEfforts === undefined ? undefined
    : selectedModelInfo?.reasoningDisabledSupported && !catalogEfforts.includes("none")
      ? ["none", ...catalogEfforts] : catalogEfforts;
  const supportedReasoningVariants = catalogChoices !== undefined
    ? catalogChoices.map((level) => ({
      key: level,
      level,
      displayKey: `provider.reasoning_${level}`,
      requestMode: selectedModelInfo?.thinkingTypes?.includes("adaptive")
        ? "adaptive_thinking_effort"
        : selectedModelInfo?.thinkingTypes?.includes("enabled")
          ? "manual_thinking_effort"
          : "",
    }))
    : reasoningVariants?.variants ?? [];
  const supportsReasoning = supportedReasoningVariants.length > 0;
  const hasUnsupportedReasoningVariant =
    thinkingLevel !== "default" && !supportedReasoningVariants.some((variant) => variant.key === thinkingLevel);
  const protocolAutoNegotiation = apiType === "auto";
  const modelChoices = models.filter((item) => hasExplicitProviderModel(provider, item.id));
  const hasModelList = modelChoices.length > 0;
  const missingModel = !hasExplicitProviderModel(provider, model);
  const testingBlocked = !runtimeConnected || saving || Boolean(testingProvider) || (provider === "deepseek" && missingModel);
  const readyForModel = Boolean(apiKey.trim() || keySaved || !providerNeedsApiKey(provider));
  const saveHint = missingModel && readyForModel ? i18n.t("provider.chooseModelToSave")
    : !modelsError && keySaved && !apiKey.trim() ? i18n.t("provider.savedKeyTestHint") : "";
  const capabilities = providerCapabilities(modelCapabilities, capabilitySource);
  const apiTypeOptions = supportedApiTypeOptions(provider, model);
  const knownContextWindow = resolveContextLimit(provider, model, selectedModelInfo);
  const detectedContextWindow = firstPositiveContextWindow(selectedModelInfo)
    ?? (knownContextWindow.known ? knownContextWindow.limit : undefined);
  const contextWindowK = contextWindow.trim() ? Number(contextWindow) : 0;
  const contextWindowValid = !contextWindow.trim()
    || (Number.isInteger(contextWindowK) && contextWindowK >= 4 && contextWindowK <= 10_000);
  const sliderMax = Math.min(10_000, Math.max(1_000, Math.ceil((detectedContextWindow || 0) / 1000), contextWindowK || 0));
  const sliderValue = contextWindowValid && contextWindowK > 0
    ? Math.min(sliderMax, contextWindowK)
    : Math.min(sliderMax, Math.max(4, Math.ceil((detectedContextWindow || 128_000) / 1000)));

  if (providerPickerOnly) {
    return (
      <Card className="p-4">
        <SettingsFieldLabel label={i18n.t("provider.apiProvider")} heading onboardingTarget="connection">
          <AppSelect
            value={provider}
            onValueChange={(value) => onProviderChange(value)}
            className="w-full"
            options={[
              { value: "gemini", label: "Google AI Studio" },
              { value: "anthropic", label: "Anthropic" },
              { value: "openai", label: "OpenAI" },
              { value: "deepseek", label: "DeepSeek" },
              { value: "openrouter", label: "OpenRouter" },
              { value: "ollama", label: "Ollama" },
              { value: "vertexai", label: "Vertex AI" },
              { value: "custom", label: i18n.t("provider.customEndpoint") },
              { value: "chatgpt", label: "ChatGPT" },
            ]}
          />
        </SettingsFieldLabel>
      </Card>
    );
  }

  return (
    <Card as="form" onSubmit={onSubmit} className="p-4">
      <div className="grid gap-4">
        <SettingsFieldLabel label={i18n.t("provider.apiProvider")} heading onboardingTarget="connection">
          <AppSelect
            value={provider}
            onValueChange={(value) => onProviderChange(value)}
            className="w-full"
            options={[
              { value: "gemini", label: "Google AI Studio" },
              { value: "anthropic", label: "Anthropic" },
              { value: "openai", label: "OpenAI" },
              { value: "deepseek", label: "DeepSeek" },
              { value: "openrouter", label: "OpenRouter" },
              { value: "ollama", label: "Ollama" },
              { value: "vertexai", label: "Vertex AI" },
              { value: "custom", label: i18n.t("provider.customEndpoint") },
              { value: "chatgpt", label: "ChatGPT" },
            ]}
          />
          <div className="mt-2 flex flex-wrap gap-1.5">
            {capabilities.map((capability) => (
              <Badge key={capability.label} tone={capability.tone} className="h-6 px-2 text-2xs">
                {capability.label}
              </Badge>
            ))}
          </div>
        </SettingsFieldLabel>
        <SettingsFieldLabel label={i18n.t("provider.apiKey")} onboardingTarget="credentials">
          {providerNeedsApiKey(provider) ? (
            <Input
              spellCheck={false}
              autoCorrect="off"
              autoCapitalize="off"
              value={apiKey}
              disabled={credentialsLocked}
              onChange={(event) => onApiKeyChange(event.target.value)}
              type="password"
              placeholder={keySaved ? i18n.t("provider.savedKeyHint") : i18n.t("provider.apiKeyPlaceholder")}
              className="w-full"
              autoComplete="off"
            />
          ) : (
            <Input
              value={i18n.t("provider.noKeyNeeded")}
              readOnly
              className="w-full bg-muted text-muted-foreground"
            />
          )}
        </SettingsFieldLabel>
        {requiresBaseUrl ? (
          <SettingsFieldLabel label={i18n.t("provider.baseUrl")} onboardingTarget="endpoint">
            <Input
              spellCheck={false}
              autoCorrect="off"
              autoCapitalize="off"
              value={baseUrl}
              disabled={credentialsLocked}
              onChange={(event) => onBaseUrlChange(event.target.value)}
              className="w-full"
            />
          </SettingsFieldLabel>
        ) : null}
        {provider !== "chatgpt" ? (
          <div>
            <label className="flex cursor-pointer items-start gap-3 rounded-xl border border-border bg-background px-3 py-3">
              <Checkbox
                checked={protocolAutoNegotiation}
                onCheckedChange={(checked) => onProtocolAutoNegotiationChange(checked)}
                aria-label={i18n.t("provider.protocolAutoNegotiation")}
                className="mt-0.5"
              />
              <span className="min-w-0">
                <span className="block text-sm font-medium text-foreground">{i18n.t("provider.protocolAutoNegotiation")}</span>
                <span className="mt-0.5 block text-xs leading-5 text-muted-foreground">{i18n.t("provider.protocolAutoNegotiationHint")}</span>
              </span>
            </label>
          </div>
        ) : null}
        <SettingsFieldLabel label={i18n.t("provider.model")} onboardingTarget="model">
          <div className="flex min-w-0 items-center gap-2">
            {hasModelList ? (
              <AppSelect
                value={missingModel ? "" : model}
                onValueChange={(value) => onModelChange(value)}
                className="w-full"
                options={[
                  ...(!modelChoices.some((item) => item.id === model) ? [{ value: missingModel ? "" : model, label: missingModel ? i18n.t("provider.selectModel") : model, disabled: missingModel }] : []),
                  ...modelChoices.map((item) => ({ value: item.id, label: item.label || item.id })),
                ]}
              />
            ) : (
                <Input
                spellCheck={false}
                autoCorrect="off"
                autoCapitalize="off"
                value={missingModel ? "" : model}
                onChange={(event) => onModelChange(event.target.value)}
                placeholder={i18n.t("provider.modelPlaceholder")}
                className="w-full min-w-0"
              />
            )}
            <Button
              type="button"
              variant="outline"
              className="shrink-0"
              onClick={onLoadModels}
              data-onboarding-provider="models-refresh"
              disabled={!runtimeConnected || loadingModels || saving}
            >
              {loadingModels ? <Loader2 className="h-4 w-4 animate-spin" /> : <RefreshCw className="h-4 w-4" />}
              {i18n.t("provider.refreshModels")}
            </Button>
          </div>
          {modelsError ? <div className="mt-1.5 text-xs text-destructive/80">{modelsError}</div> : null}
          {hasModelList && !modelsError ? (
            <div className="mt-1.5 text-xs text-muted-foreground">{i18n.t("provider.fetchedModels", { count: modelChoices.length })}</div>
          ) : null}
        </SettingsFieldLabel>
        <SettingsFieldLabel label={i18n.t("provider.contextWindow")}>
          <div className="grid gap-2">
            <Slider
              min={4}
              max={sliderMax}
              step={1}
              value={sliderValue}
              onChange={(event) => onContextWindowChange(event.target.value)}
              aria-label={i18n.t("provider.contextWindow")}
              className="mt-2 h-1.5 w-full cursor-pointer appearance-none rounded-full bg-muted accent-primary"
            />
            <div className="flex min-w-0 items-center gap-2">
              <div className="relative min-w-0 flex-1">
                <Input
                  spellCheck={false}
                  type="number"
                  min={4}
                  max={10_000}
                  step={1}
                  value={contextWindow}
                  onChange={(event) => onContextWindowChange(event.target.value)}
                  placeholder={i18n.t("provider.contextWindowAuto")}
                  aria-label={i18n.t("provider.contextWindowInput")}
                  className="w-full pr-10"
                />
                <span className="pointer-events-none absolute inset-y-0 right-3 flex items-center text-xs text-muted-foreground">K</span>
              </div>
              <Button type="button" variant="outline" className="shrink-0" disabled={!contextWindow} onClick={() => onContextWindowChange("")}>
                {i18n.t("provider.contextWindowAuto")}
              </Button>
            </div>
          </div>
          <div className={`mt-1.5 text-xs ${contextWindowValid ? "text-muted-foreground" : "text-destructive/80"}`}>
            {contextWindowValid
              ? i18n.t("provider.contextWindowHint", {
                  detected: detectedContextWindow ? `${Math.ceil(detectedContextWindow / 1000)}K` : i18n.t("provider.contextWindowUnknown"),
                })
              : i18n.t("provider.contextWindowInvalid")}
          </div>
        </SettingsFieldLabel>
        <SettingsFieldLabel label={i18n.t("provider.apiType")}>
          <AppSelect
            value={apiType}
            onValueChange={(value) => onApiTypeChange(value as ProviderApiType)}
            className="w-full"
            options={[
              ...apiTypeOptions.map((option) => ({ value: option, label: i18n.t(`provider.apiType_${option}`) })),
              ...(!apiTypeOptions.includes(apiType) ? [{ value: apiType, label: i18n.t(`provider.apiType_${apiType}`), disabled: true }] : []),
            ]}
          />
          {savedResolvedApiType ? (
            <span className="text-xs text-muted-foreground">
              {i18n.t("provider.effectiveApiType", { protocol: i18n.t(`provider.apiType_${savedResolvedApiType}`) })}
            </span>
          ) : null}
          <div className="mt-1.5 text-xs text-muted-foreground">{i18n.t("provider.apiTypeHint")}</div>
        </SettingsFieldLabel>
        {supportsReasoning || hasUnsupportedReasoningVariant ? (
          <SettingsFieldLabel label={i18n.t("provider.reasoningEffort")}>
            <AppSelect
              value={thinkingLevel}
              onValueChange={(value) => onThinkingLevelChange(value)}
              className="w-full"
              options={[
                { value: "default", label: i18n.t("provider.reasoning_default") },
                ...(hasUnsupportedReasoningVariant ? [{ value: thinkingLevel, label: i18n.t("provider.reasoningUnsupported", { level: thinkingLevel }), disabled: true }] : []),
                ...supportedReasoningVariants.map((variant) => ({ value: variant.key, label: i18n.t(variant.displayKey) })),
              ]}
            />
            {hasUnsupportedReasoningVariant
              ? <InlineAlert tone="warning" className="mt-1.5">{i18n.t("provider.reasoningUnsupportedHint")}</InlineAlert>
              : <div className="mt-1.5 text-xs text-muted-foreground">{i18n.t("provider.reasoningEffortHint")}</div>}
          </SettingsFieldLabel>
        ) : null}
      </div>
      <div data-onboarding-provider="actions" className="mt-5 flex flex-wrap justify-end gap-2">
        <div aria-live="polite" className="min-h-5 w-full text-xs text-muted-foreground">{providerTestMessage || saveHint}</div>
        <Button type="button" variant="outline" disabled={testingBlocked} onClick={() => onTestProvider("text")}>
          {testingProvider === "text" ? <Loader2 className="h-4 w-4 animate-spin" /> : <MessageSquare className="h-4 w-4" />}
          {i18n.t("provider.testConnection")}
        </Button>
        <Button type="button" variant="outline" disabled={testingBlocked} onClick={() => onTestProvider("structured")}>
          {testingProvider === "structured" ? <Loader2 className="h-4 w-4 animate-spin" /> : <Check className="h-4 w-4" />}
          {i18n.t("provider.testStructured")}
        </Button>
        <Button type="button" variant="outline" disabled={testingBlocked} onClick={() => onTestProvider("vision")}>
          {testingProvider === "vision" ? <Loader2 className="h-4 w-4 animate-spin" /> : <Eye className="h-4 w-4" />}
          {i18n.t("provider.testVision")}
        </Button>
        <Button disabled={!runtimeConnected || saving || !contextWindowValid || hasUnsupportedReasoningVariant || !readyForModel || missingModel} type="submit">
          {saving ? <Loader2 className="h-4 w-4 animate-spin" /> : null}
          {i18n.t("common.save")}
        </Button>
      </div>
    </Card>
  );
}

function firstPositiveContextWindow(model: ProviderModelInfo | undefined): number | undefined {
  for (const value of [model?.modelContextWindow, model?.inputTokenLimit, model?.contextWindow, model?.maxInputTokens]) {
    if (typeof value === "number" && Number.isFinite(value) && value > 0) {
      return value;
    }
  }
  return undefined;
}

export function VisionProfileSetup({
  provider,
  apiKey,
  baseUrl,
  model,
  enabled,
  saving,
  runtimeConnected,
  keySaved = false,
  configured = false,
  onProviderChange,
  onApiKeyChange,
  onBaseUrlChange,
  onModelChange,
  onEnabledChange,
  onSubmit,
  onClear,
}: VisionProfileSetupProps) {
  const requiresBaseUrl = PROVIDERS_REQUIRING_BASE_URL.includes(provider);
  const missingModel = !hasExplicitProviderModel(provider, model);
  const saveDisabled =
    !runtimeConnected || saving || Boolean(enabled && !missingModel && providerNeedsApiKey(provider) && !apiKey.trim() && !keySaved);

  return (
    <Card as="form" onSubmit={onSubmit} className="p-4">
      <div className="grid gap-4">
        <label className="flex cursor-pointer items-start gap-2 text-sm">
          <Checkbox
            checked={enabled && !missingModel}
            disabled={!provider || missingModel}
            onCheckedChange={(checked) => onEnabledChange(checked)}
            className="mt-0.5"
          />
          <span>
            <span className="block font-medium text-foreground">{i18n.t("vision.enabledLabel")}</span>
            {(!enabled || missingModel) ? (
              <span className="block text-muted-foreground">
                {i18n.t(!provider ? "vision.providerRequired" : missingModel ? "vision.modelRequired" : "vision.disabledDescription")}
              </span>
            ) : null}
          </span>
        </label>
        <SettingsFieldLabel label={i18n.t("provider.apiProvider")}>
          <AppSelect
            value={provider}
            onValueChange={(value) => onProviderChange(value)}
            className="w-full"
            options={[
              { value: "", label: i18n.t("vision.notConfigured") },
              { value: "gemini", label: "Google AI Studio" },
              { value: "anthropic", label: "Anthropic" },
              { value: "openai", label: "OpenAI" },
              { value: "deepseek", label: "DeepSeek" },
              { value: "openrouter", label: "OpenRouter" },
              { value: "ollama", label: "Ollama" },
              { value: "vertexai", label: "Vertex AI" },
              { value: "custom", label: i18n.t("provider.customEndpoint") },
            ]}
          />
        </SettingsFieldLabel>
        {provider ? (
          <>
            <SettingsFieldLabel label={i18n.t("provider.apiKey")}>
              {providerNeedsApiKey(provider) ? (
                <Input
                  spellCheck={false}
                  autoCorrect="off"
                  autoCapitalize="off"
                  value={apiKey}
                  onChange={(event) => onApiKeyChange(event.target.value)}
                  type="password"
                  placeholder={keySaved ? i18n.t("provider.savedKeyHint") : i18n.t("provider.apiKeyPlaceholder")}
                  className="w-full"
                  autoComplete="off"
                />
              ) : (
                <Input
                  value={i18n.t("provider.noKeyNeeded")}
                  readOnly
                  className="w-full bg-muted text-muted-foreground"
                />
              )}
            </SettingsFieldLabel>
            {requiresBaseUrl ? (
              <SettingsFieldLabel label={i18n.t("provider.baseUrl")}>
              <Input
                  spellCheck={false}
                  autoCorrect="off"
                  autoCapitalize="off"
                  value={baseUrl}
                  onChange={(event) => onBaseUrlChange(event.target.value)}
                  className="w-full"
                />
              </SettingsFieldLabel>
            ) : null}
            <SettingsFieldLabel label={i18n.t("provider.model")}>
              <Input
                spellCheck={false}
                autoCorrect="off"
                autoCapitalize="off"
                value={missingModel ? "" : model}
                onChange={(event) => onModelChange(event.target.value)}
                placeholder={i18n.t("provider.modelPlaceholder")}
                className="w-full"
              />
            </SettingsFieldLabel>
          </>
        ) : null}
      </div>
      <div className="mt-5 flex flex-wrap justify-end gap-2">
        {configured ? (
          <Button type="button" variant="outline" disabled={!runtimeConnected || saving} onClick={onClear}>
            {i18n.t("vision.clearProfile")}
          </Button>
        ) : null}
        <Button disabled={saveDisabled} type="submit">
          {saving ? <Loader2 className="h-4 w-4 animate-spin" /> : null}
          {i18n.t("common.save")}
        </Button>
      </div>
    </Card>
  );
}

function SettingsFieldLabel({ label, children, onboardingTarget, heading = false }: { label: string; children: ReactNode; onboardingTarget?: string; heading?: boolean }) {
  return (
    <label data-onboarding-provider={onboardingTarget} className="grid min-w-0 gap-2 text-sm">
      <span className={heading ? "truncate text-sm font-semibold leading-5 tracking-normal text-foreground" : "truncate font-medium text-muted-foreground"}>{label}</span>
      {children}
    </label>
  );
}
