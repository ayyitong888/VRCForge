import { findProviderModelInfo } from "../../lib/conversation-utils";
import { providerChoice, providerDraft } from "./connection-presets";
import { usePredictionModelPreferences } from "./use-prediction-model-preferences";
import { FormEvent, useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  AppBootstrap,
  ProviderModelInfo,
  ProviderApiType,
  ProviderGatewayConfig,
  ProviderReasoningVariants,
  fetchProviderModels,
  fetchReasoningVariants,
  testProviderCapability,
  updateApiConfig,
  updateVisionConfig,
} from "../../lib/api";
import { defaultBaseUrlForProvider, defaultModelForProvider, providerDisplayName, providerNeedsApiKey } from "../../lib/provider-ui";
import { hasSavedProviderKey } from "../../lib/provider-key-state";
import { hasExplicitProviderModel, protocolForModelChange, supportedApiTypeOptions } from "../../lib/provider-protocol-options";
import { formatVertexProjectLocation, parseVertexProjectLocation, updateVertexAccount } from "../../lib/vertex-account";
import type { VertexAccount } from "../../lib/vertex-account";

type ApiConfig = AppBootstrap["apiConfig"];
type VisionConfig = AppBootstrap["visionConfig"];

export type ProviderSnapshot = {
  provider: string;
  providerLabel: string;
  model: string;
};

export type ModelOptionsScope = {
  provider: string;
  baseUrl: string;
  apiType?: ProviderApiType;
  draftCredentials?: boolean;
};

type UseProviderSettingsParams = {
  endpoint: string;
  runtimeConnected: boolean;
  apiConfig?: ApiConfig;
  visionConfig?: VisionConfig;
  startRuntime: () => Promise<string | null>;
  refresh: (target?: string) => Promise<void>;
  setError: (message: string) => void;
};

export function useProviderSettings({
  endpoint,
  runtimeConnected,
  apiConfig,
  visionConfig,
  startRuntime,
  refresh,
  setError,
}: UseProviderSettingsParams) {
  const { t } = useTranslation();
  const [apiProvider, setApiProvider] = useState("gemini");
  const selectedApiProvider = useRef(apiProvider);
  selectedApiProvider.current = apiProvider;
  const endpointRef = useRef(endpoint);
  endpointRef.current = endpoint;
  const [apiKey, setApiKey] = useState("");
  const [apiBaseUrl, setApiBaseUrl] = useState("");
  const [apiModel, setApiModel] = useState("gemini-2.5-flash");
  const [apiType, setApiType] = useState<ProviderApiType>("auto");
  const [apiGateway, setApiGateway] = useState<ProviderGatewayConfig>({ mode: "default", headers: [] });
  // Provider default (send nothing) is distinct from an explicit `none` variant.
  const [apiThinkingLevel, setApiThinkingLevel] = useState("default");
  const [reasoningVariants, setReasoningVariants] = useState<ProviderReasoningVariants | null>(null);
  const [savingApiConfig, setSavingApiConfig] = useState(false);
  const [savingVertexAccount, setSavingVertexAccount] = useState(false);
  const [vertexAccountResult, setVertexAccountResult] = useState<VertexAccount | null>(null);
  const [visionProvider, setVisionProvider] = useState("");
  const selectedVisionProvider = useRef(visionProvider);
  selectedVisionProvider.current = visionProvider;
  const [visionApiKey, setVisionApiKey] = useState("");
  const [visionBaseUrl, setVisionBaseUrl] = useState("");
  const [visionApiType, setVisionApiType] = useState<ProviderApiType>("auto");
  const [visionGateway, setVisionGateway] = useState<ProviderGatewayConfig>({ mode: "default", headers: [] });
  const [visionModel, setVisionModel] = useState("");
  // Dedicated image routing is opt-in. When disabled, the current chat model
  // receives image attachments directly.
  const [visionEnabled, setVisionEnabled] = useState(false);
  const [savingVisionConfig, setSavingVisionConfig] = useState(false);
  const [modelOptions, setModelOptions] = useState<ProviderModelInfo[]>([]);
  const [modelOptionsScope, setModelOptionsScope] = useState<ModelOptionsScope | null>(null);
  const [loadingModels, setLoadingModels] = useState(false);
  const [modelsError, setModelsError] = useState("");
  const [testingProvider, setTestingProvider] = useState("");
  const [providerTestMessage, setProviderTestMessage] = useState("");
  const [providerTestPassed, setProviderTestPassed] = useState(false);
  const [providerConnectedAt, setProviderConnectedAt] = useState(0);
  const [providerTestFingerprint, setProviderTestFingerprint] = useState("");
  const [providerTestCredentialFingerprint, setProviderTestCredentialFingerprint] = useState("");
  const [providerTestEndpoint, setProviderTestEndpoint] = useState("");
  const providerTestGeneration = useRef(0);
  const modelLoadGeneration = useRef(0);
  const previousExplicitProtocol = useRef<{ provider: string; apiType: ProviderApiType } | null>(null);
  const savedConnection = JSON.stringify([apiConfig?.provider, apiConfig?.base_url, apiConfig?.model,
    apiConfig?.api_type, apiConfig?.apiType, apiConfig?.credentialFingerprint, apiConfig?.apiKeyPresent,
    apiConfig?.configured, publicGatewayScope(apiConfig?.gateway)]);

  useEffect(() => {
    setApiThinkingLevel(apiConfig?.thinking_level || "default");
  }, [savedConnection, apiConfig?.thinking_level]);

  useEffect(() => {
    if (!apiConfig) {
      return;
    }
    // A probe must never outlive the persisted provider credentials it tested.
    // Invalidate its generation before a late response can repopulate green
    // state for a changed account or saved key.
    providerTestGeneration.current += 1;
    modelLoadGeneration.current += 1;
    setLoadingModels(false);
    setTestingProvider("");
    setApiKey("");
    setApiProvider(apiConfig.provider || "gemini");
    setApiBaseUrl(apiConfig.base_url || "");
    setApiModel(apiConfig.model || defaultModelForProvider(apiConfig.provider || "gemini"));
    setApiType(apiConfig.api_type || apiConfig.apiType || "auto");
    setApiGateway(apiConfig.gateway ?? { mode: "default", headers: [] });
    previousExplicitProtocol.current = null;
    setModelOptions([]);
    setModelOptionsScope(null);
    setModelsError("");
    setProviderTestMessage("");
    setProviderTestPassed(false);
    setProviderTestFingerprint("");
    setProviderTestCredentialFingerprint("");
    setProviderTestEndpoint("");
  }, [savedConnection]);

  useEffect(() => {
    // A probe belongs to one runtime endpoint. Reconnecting or switching the
    // managed runtime invalidates its result before a late response can be
    // displayed as current.
    providerTestGeneration.current += 1;
    modelLoadGeneration.current += 1;
    setLoadingModels(false);
    setTestingProvider("");
    setModelsError("");
    setProviderTestMessage("");
    setProviderTestPassed(false);
    setProviderTestFingerprint("");
    setProviderTestCredentialFingerprint("");
    setProviderTestEndpoint("");
  }, [endpoint, runtimeConnected]);

  const draftCredentials = Boolean(apiKey.trim()) || apiProvider === "custom" && (
    apiGateway.headers.some(row => Boolean(row.value)) || publicGatewayScope(apiGateway) !== publicGatewayScope(apiConfig?.gateway)
  );
  useEffect(() => {
    if (draftCredentials || !runtimeConnected || !apiConfig?.configured || apiConfig.provider === "chatgpt" || apiProvider !== apiConfig.provider
        || apiModel !== apiConfig.model
        || apiBaseUrl.trim() !== (apiConfig.base_url || "").trim()) return;
    const generation = modelLoadGeneration.current;
    let active = true;
    // Capacity is metadata, not a generation probe. Load it for the saved model
    // so the chat meter works without opening Settings and pressing Load models.
    void fetchProviderModels(endpoint, {
      provider: apiConfig.provider, api_key: "", base_url: apiConfig.base_url || "",
      model: apiConfig.model, api_type: apiConfig.api_type || apiConfig.apiType,
    }).then((payload) => {
      if (!active || generation !== modelLoadGeneration.current) return;
      setModelOptions(payload.models || []);
      setModelOptionsScope({ provider: payload.provider || apiConfig.provider, baseUrl: payload.baseUrl || apiConfig.base_url || "", apiType: apiConfig.api_type || apiConfig.apiType });
    }).catch(() => { /* Unavailable metadata remains unknown; never invent a cap. */ });
    return () => { active = false; };
  }, [endpoint, runtimeConnected, apiConfig?.configured, apiConfig?.provider, apiConfig?.model,
    apiConfig?.base_url, apiConfig?.api_type, apiConfig?.apiType, apiConfig?.credentialFingerprint, apiProvider, apiModel, apiBaseUrl, draftCredentials]);

  useEffect(() => {
    let cancelled = false;
    if (!runtimeConnected || !endpoint || !apiProvider || apiProvider === "chatgpt" || !apiModel.trim()) {
      setReasoningVariants(null);
      return () => {
        cancelled = true;
      };
    }
    setReasoningVariants(null);
    void fetchReasoningVariants(endpoint, { provider: apiProvider, model: apiModel.trim(), api_type: apiType })
      .then((descriptor) => {
        if (cancelled) {
          return;
        }
        setReasoningVariants(descriptor);
      })
      .catch(() => {
        if (!cancelled) {
          setReasoningVariants(null);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [endpoint, runtimeConnected, apiProvider, apiModel, apiType]);

  useEffect(() => {
    if (!visionConfig) {
      return;
    }
    setVisionApiKey("");
    setVisionProvider(visionConfig.provider || "");
    setVisionApiType(visionConfig.api_type ?? "chat_completions");
    setVisionGateway(visionConfig.gateway ?? { mode: "default", headers: [] });
    setVisionBaseUrl(visionConfig.base_url || "");
    const model = visionConfig.model || "";
    const hasModel = hasExplicitProviderModel(visionConfig.provider || "", model);
    setVisionModel(hasModel ? model : "");
    setVisionEnabled(visionConfig.enabled === true && hasModel);
  }, [visionConfig?.provider, visionConfig?.base_url, visionConfig?.model, visionConfig?.api_type, visionConfig?.enabled, publicGatewayScope(visionConfig?.gateway)]);

  const savedCustomUrl = apiConfig?.provider === "custom" ? apiConfig.base_url : apiConfig?.savedProviderBaseUrls?.custom;
  const visionCustomUrl = visionConfig?.provider === "custom" ? visionConfig.base_url : savedCustomUrl;
  const matchesEndpoint = apiProvider !== "custom" || apiBaseUrl.trim() === savedCustomUrl;
  const matchesSavedApi = apiConfig?.provider === apiProvider && matchesEndpoint;
  const apiKeySaved = matchesEndpoint && hasSavedProviderKey(apiProvider, apiConfig, visionConfig);
  const visionKeySaved = hasSavedProviderKey(visionProvider, visionConfig, apiConfig)
    && (visionProvider !== "custom" || visionBaseUrl.trim() === visionCustomUrl);
  const savedProvider = apiConfig?.provider || "gemini";
  const savedProviderLabel = apiConfig?.providerLabel || providerDisplayName(savedProvider);
  const savedModel = apiConfig?.model || defaultModelForProvider(savedProvider);
  const savedBaseUrl = apiConfig?.base_url || "";
  const providerConfigured = runtimeConnected && apiConfig?.configured === true;
  const providerSnapshot: ProviderSnapshot = {
    provider: savedProvider,
    providerLabel: savedProviderLabel,
    model: savedModel,
  };
  const persistedProviderFingerprint = apiConfig
    ? providerFingerprint({ provider: savedProvider, baseUrl: savedBaseUrl, model: savedModel, apiType: apiConfig.api_type || apiConfig.apiType || "auto" })
    : "";
  const persistedProviderConfigured = apiConfig?.configured === true;
  useEffect(() => {
    setVertexAccountResult(null);
  }, [endpoint, apiConfig?.vertexAccount?.credentialFingerprint]);
  const vertexAccount = vertexAccountResult ?? apiConfig?.vertexAccount;
  const credentialFingerprint = savedProvider === "vertexai"
    ? vertexAccount?.credentialFingerprint ?? apiConfig?.credentialFingerprint
    : apiConfig?.credentialFingerprint;
  const runtimeProviderScope = useMemo(() => ({
    endpoint,
    provider: savedProvider,
    model: savedModel,
    fingerprint: persistedProviderFingerprint,
    credentialFingerprint,
    configured: runtimeConnected && persistedProviderConfigured && credentialFingerprint !== undefined,
  }), [endpoint, savedProvider, savedModel, persistedProviderFingerprint, credentialFingerprint, runtimeConnected, persistedProviderConfigured]);
  const runtimeProviderScopeRef = useRef(runtimeProviderScope);
  runtimeProviderScopeRef.current = runtimeProviderScope;
  const [runtimeProviderEvidence, setRuntimeProviderEvidence] = useState<{ scope: typeof runtimeProviderScope; connectedAt: number }>();

  function bindRuntimeProviderConnection(targetEndpoint: string, provider: string, model: string): (() => void) | undefined {
    const scope = runtimeProviderScopeRef.current;
    if (!scope.configured || scope.endpoint !== targetEndpoint || scope.provider !== provider || scope.model !== model) return;
    let confirmed = false;
    return () => {
      if (confirmed || runtimeProviderScopeRef.current !== scope) return;
      confirmed = true;
      setRuntimeProviderEvidence({ scope, connectedAt: Date.now() });
    };
  }

  const editorModels = modelOptionsScope?.provider === apiProvider
    && (apiProvider !== "custom" || (modelOptionsScope.baseUrl.trim() === apiBaseUrl.trim()
      && modelOptionsScope.apiType === apiType)) ? modelOptions : [];
  const selectedModelInfo = editorModels.find((item) => item.id === apiModel);
  const selectedModelCapabilities = selectedModelInfo?.capabilities ??
    (matchesSavedApi && apiConfig?.model === apiModel ? apiConfig.capabilities : undefined);
  const selectedModelCapabilitySource = selectedModelInfo?.capabilitySource ??
    (matchesSavedApi && apiConfig?.model === apiModel ? apiConfig.capabilitySource : undefined);

  async function ensureRuntime(): Promise<string | null> {
    if (runtimeConnected) {
      return endpoint;
    }
    return startRuntime();
  }

  async function changeVertexAccount(file: File | null, target: "api" | "vision") {
    setSavingVertexAccount(true);
    try {
      const targetEndpoint = await ensureRuntime();
      if (!targetEndpoint) throw new Error("runtime");
      const result = await updateVertexAccount(targetEndpoint, file ? await file.text() : null);
      if (endpointRef.current !== targetEndpoint) return;
      setVertexAccountResult(result);
      const selected = target === "api" ? selectedApiProvider : selectedVisionProvider;
      if (file && selected.current === "vertexai") {
        const update = target === "api" ? setApiBaseUrl : setVisionBaseUrl;
        update((value) => formatVertexProjectLocation(result.projectId, parseVertexProjectLocation(value).region));
      }
      if (selectedApiProvider.current === "vertexai") {
        invalidateProviderTest();
        setModelOptions([]);
        setModelOptionsScope(null);
      }
    } finally {
      setSavingVertexAccount(false);
    }
  }

  function vertexActions(target: "api" | "vision") {
    return {
      vertexAccountConfigured: Boolean(vertexAccount?.configured),
      vertexAccountSaving: savingVertexAccount,
      onImportVertexAccount: (file: File) => changeVertexAccount(file, target),
      onClearVertexAccount: () => changeVertexAccount(null, target),
    };
  }

  async function saveApiProvider(event?: FormEvent) {
    event?.preventDefault();
    if (!hasExplicitProviderModel(apiProvider, apiModel)) {
      setModelsError(t("provider.selectModel"));
      return;
    }
    if (
      !apiProvider
      || apiProvider === "chatgpt"
      || !apiModel
      || (providerNeedsApiKey(apiProvider) && !apiKey.trim() && !apiKeySaved
        && !(apiProvider === "custom" && apiGateway.mode === "none"))
    ) {
      return;
    }
    setSavingApiConfig(true);
    setError("");
    try {
      const targetEndpoint = await ensureRuntime();
      if (!targetEndpoint) {
        return;
      }
      // A successful save changes the credential binding even when provider,
      // model and endpoint stay identical. Require a fresh probe for the new
      // persisted configuration.
      invalidateProviderTest();
      await updateApiConfig(targetEndpoint, {
        provider: apiProvider,
        api_key: apiKey.trim(),
        base_url: apiBaseUrl.trim(),
        model: apiModel.trim(),
        api_type: apiType,
        ...(apiProvider === "custom" ? { gateway: apiGateway } : {}),
        thinking_level: apiThinkingLevel === "default" ? "" : apiThinkingLevel,
      });
      setApiKey("");
      if (apiProvider === "custom") setApiGateway(maskGatewayValues);
      await refresh(targetEndpoint);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setSavingApiConfig(false);
    }
  }

  function handleProviderChange(choice: string) {
    const draft = providerDraft(choice, savedCustomUrl);
    const { provider } = draft;
    previousExplicitProtocol.current = null;
    setApiProvider(provider);
    setApiKey("");
    setApiGateway({ mode: "default", headers: [] });
    setApiModel(draft.model ?? defaultModelForProvider(provider));
    setApiType(draft.apiType ?? "auto");
    const defaultUrl = provider === "vertexai" && vertexAccount?.projectId
      ? formatVertexProjectLocation(vertexAccount.projectId, "us-central1")
      : defaultBaseUrlForProvider(provider);
    const savedUrl = apiConfig?.savedProviderBaseUrls?.[provider];
    setApiBaseUrl(draft.baseUrl ?? (savedUrl && providerChoice(provider, savedUrl) === choice ? savedUrl : defaultUrl));
    setApiThinkingLevel("default");
    setReasoningVariants(null);
    setModelOptions([]);
    setModelOptionsScope(null);
    setModelsError("");
    invalidateProviderTest();
  }

  function handleApiModelChange(model: string) {
    setApiModel(model);
    setApiType((current) => protocolForModelChange(apiProvider, model, current));
    invalidateProviderTest();
  }

  function handleProtocolAutoNegotiationChange(enabled: boolean) {
    const explicitOptions = supportedApiTypeOptions(apiProvider, apiModel).filter((option) => option !== "auto");
    if (enabled) {
      if (apiType !== "auto" && explicitOptions.includes(apiType)) {
        previousExplicitProtocol.current = { provider: apiProvider, apiType };
      }
      setApiType("auto");
    } else {
      const previous = previousExplicitProtocol.current;
      setApiType(previous?.provider === apiProvider && previous.apiType !== "auto" && explicitOptions.includes(previous.apiType)
        ? previous.apiType
        : explicitOptions[0] || "auto");
    }
    invalidateProviderTest();
  }

  function invalidateProviderTest() {
    providerTestGeneration.current += 1;
    modelLoadGeneration.current += 1;
    setLoadingModels(false);
    setTestingProvider("");
    setModelsError("");
    setProviderTestMessage("");
    setProviderTestPassed(false);
    setProviderTestFingerprint("");
    setProviderTestCredentialFingerprint("");
    setProviderTestEndpoint("");
  }

  function handleApiKeyChange(value: string) {
    setApiKey(value);
    setModelOptionsScope(null);
    invalidateProviderTest();
  }

  function handleApiBaseUrlChange(value: string) {
    if (apiProvider === "custom" && apiBaseUrl.trim() && value.trim() !== apiBaseUrl.trim()) {
      setApiKey("");
      setApiGateway({ mode: "default", headers: [] });
    }
    setApiBaseUrl(value);
    setModelOptionsScope(null);
    invalidateProviderTest();
  }

  function handleApiGatewayChange(value: ProviderGatewayConfig) {
    setApiGateway(value);
    setModelOptionsScope(null);
    if (value.mode === "none") setApiKey("");
    invalidateProviderTest();
  }

  function handleVisionBaseUrlChange(value: string) {
    if (visionProvider === "custom" && visionBaseUrl.trim() && value.trim() !== visionBaseUrl.trim()) {
      setVisionApiKey("");
      setVisionGateway({ mode: "default", headers: [] });
    }
    setVisionBaseUrl(value);
  }

  function handleVisionGatewayChange(value: ProviderGatewayConfig) {
    setVisionGateway(value);
    if (value.mode === "none") setVisionApiKey("");
  }

  function handleApiTypeChange(value: ProviderApiType) {
    setApiType(value);
    invalidateProviderTest();
  }

  function handleApiThinkingLevelChange(value: string) {
    setApiThinkingLevel(value);
    invalidateProviderTest();
  }

  function handleVisionProviderChange(choice: string) {
    const draft = providerDraft(choice, visionCustomUrl);
    const { provider } = draft;
    setVisionProvider(provider);
    setVisionApiKey("");
    setVisionApiType(draft.apiType ?? "auto");
    setVisionGateway({ mode: "default", headers: [] });
    const model = draft.model ?? (provider ? defaultModelForProvider(provider) : "");
    const hasModel = hasExplicitProviderModel(provider, model);
    setVisionModel(hasModel ? model : "");
    setVisionBaseUrl(draft.baseUrl ?? (provider === "vertexai" && vertexAccount?.projectId
      ? formatVertexProjectLocation(vertexAccount.projectId, "us-central1")
      : provider ? defaultBaseUrlForProvider(provider) : ""));
    if (!hasModel) setVisionEnabled(false);
  }

  function handleVisionModelChange(model: string) {
    const hasModel = hasExplicitProviderModel(visionProvider, model);
    setVisionModel(hasModel ? model : "");
    if (!hasModel) setVisionEnabled(false);
  }

  async function saveVisionProfile(event?: FormEvent) {
    event?.preventDefault();
    const model = hasExplicitProviderModel(visionProvider, visionModel) ? visionModel.trim() : "";
    const enabled = visionEnabled && Boolean(model);
    if (enabled && !visionProvider) {
      setError(t("vision.providerRequired"));
      return;
    }
    if (enabled && providerNeedsApiKey(visionProvider) && !visionApiKey.trim() && !visionKeySaved
        && !(visionProvider === "custom" && visionGateway.mode === "none")) {
      return;
    }
    setSavingVisionConfig(true);
    setError("");
    try {
      const targetEndpoint = await ensureRuntime();
      if (!targetEndpoint) {
        return;
      }
      await updateVisionConfig(targetEndpoint, {
        provider: visionProvider,
        api_key: visionApiKey.trim(),
        base_url: visionBaseUrl.trim(),
        ...(visionProvider === "custom" ? { api_type: visionApiType } : {}),
        ...(visionProvider === "custom" ? { gateway: visionGateway } : {}),
        ...(model ? { model } : {}),
        enabled,
      });
      setVisionApiKey("");
      if (visionProvider === "custom") setVisionGateway(maskGatewayValues);
      await refresh(targetEndpoint);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setSavingVisionConfig(false);
    }
  }

  async function clearVisionProfile() {
    setSavingVisionConfig(true);
    setError("");
    try {
      await updateVisionConfig(endpoint, { provider: "", api_key: "", base_url: "", enabled: false });
      setVisionProvider("");
      setVisionApiKey("");
      setVisionGateway({ mode: "default", headers: [] });
      setVisionBaseUrl("");
      setVisionModel("");
      setVisionEnabled(false);
      await refresh(endpoint);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setSavingVisionConfig(false);
    }
  }

  async function loadModels() {
    if (loadingModels) {
      return;
    }
    const generation = ++modelLoadGeneration.current;
    setLoadingModels(true);
    setModelsError("");
    try {
      const targetEndpoint = await ensureRuntime();
      if (generation !== modelLoadGeneration.current) {
        return;
      }
      if (!targetEndpoint) {
        setModelsError(t("provider.coreDisconnectedModels"));
        return;
      }
      const payload = await fetchProviderModels(targetEndpoint, {
        provider: apiProvider,
        api_key: apiKey.trim(),
        base_url: apiBaseUrl.trim(),
        model: apiModel.trim(),
        api_type: apiType,
        ...(apiProvider === "custom" ? { gateway: apiGateway } : {}),
      });
      if (generation !== modelLoadGeneration.current) {
        return;
      }
      const models = payload.models || [];
      setModelOptions(models);
      setModelOptionsScope({
        provider: payload.provider || apiProvider, baseUrl: payload.baseUrl || apiBaseUrl.trim(), apiType,
        draftCredentials,
      });
      if (models.length === 0) {
        setModelsError(t("provider.noModelsReturned"));
      }
    } catch (cause) {
      if (generation === modelLoadGeneration.current) {
        setModelOptions([]);
        setModelOptionsScope(null);
        setModelsError(cause instanceof Error ? cause.message : String(cause));
      }
    } finally {
      if (generation === modelLoadGeneration.current) {
        setLoadingModels(false);
      }
    }
  }

  async function runProviderTest(capability: "text" | "structured" | "vision") {
    if ((apiProvider === "deepseek" || apiProvider === "custom") && !hasExplicitProviderModel(apiProvider, apiModel)) {
      setModelsError(t("provider.selectModel"));
      return;
    }
    if (testingProvider) {
      return;
    }
    setTestingProvider(capability);
    const generation = ++providerTestGeneration.current;
    setProviderTestMessage("");
    setProviderTestPassed(false);
    setProviderTestFingerprint("");
    setModelsError("");
    try {
      const targetEndpoint = await ensureRuntime();
      if (generation !== providerTestGeneration.current) {
        return;
      }
      if (!targetEndpoint) {
        setModelsError("Runtime is not connected.");
        return;
      }
      const payload = await testProviderCapability(targetEndpoint, {
        provider: apiProvider,
        api_key: apiKey.trim(),
        base_url: apiBaseUrl.trim(),
        model: apiModel.trim(),
        api_type: apiType,
        ...(apiProvider === "custom" ? { gateway: apiGateway } : {}),
        thinking_level: apiThinkingLevel === "default" ? "" : apiThinkingLevel,
        capability,
      });
      const attempts = payload.attempts?.map((item) => `${item.model} / ${item.apiType}: ${item.status}`).join("; ");
      if (generation !== providerTestGeneration.current) {
        return;
      }
      setProviderTestMessage(`${payload.capability}: ${payload.status} - ${payload.message}${attempts ? ` (${attempts})` : ""}`);
      const passed = capability === "text" && Boolean(payload.ok);
      setProviderTestPassed(passed);
      setProviderConnectedAt(passed ? Date.now() : 0);
      setProviderTestFingerprint(passed ? providerFingerprint({ provider: apiProvider, baseUrl: apiBaseUrl, model: apiModel, apiType }) : "");
      setProviderTestCredentialFingerprint(passed
        ? payload.credentialFingerprint ?? (!apiKey.trim() ? credentialFingerprint || "" : "")
        : "");
      setProviderTestEndpoint(passed ? targetEndpoint : "");
      if (!payload.ok && payload.status !== "skipped") {
        setModelsError(payload.message);
      }
    } catch (cause) {
      if (generation === providerTestGeneration.current) {
        setModelsError(cause instanceof Error ? cause.message : String(cause));
      }
    } finally {
      if (generation === providerTestGeneration.current) {
        setTestingProvider("");
      }
    }
  }

  const persistedProviderTestPassed = providerTestPassed
    && runtimeConnected
    && persistedProviderConfigured
    && !apiKey.trim()
    && providerTestFingerprint === persistedProviderFingerprint
    && providerTestEndpoint === endpoint
    && credentialFingerprint !== undefined
    && providerTestCredentialFingerprint === credentialFingerprint;

  const predictionProvider = savedProvider.trim().toLowerCase();
  const savedModels = modelOptionsScope && !modelOptionsScope.draftCredentials
    && modelOptionsScope.provider.trim().toLowerCase() === predictionProvider
    && (predictionProvider !== "custom" || modelOptionsScope.apiType === (apiConfig?.api_type || apiConfig?.apiType))
    && modelOptionsScope.baseUrl.trim() === savedBaseUrl.trim() ? modelOptions : [];
  const prediction = usePredictionModelPreferences(
    predictionProvider, savedModel, savedBaseUrl, apiConfig?.api_type ?? apiConfig?.apiType ?? "auto",
  );

  return {
    providerConfigured,
    providerSnapshot,
    currentModelInfo: findProviderModelInfo(savedModels, savedModel),
    effectivePredictionModel: prediction.effectiveInputPredictionModel,
    predictionReasoningEffort: prediction.inputPredictionReasoningEffort,
    providerConnectedAt,
    providerRuntimeConnectedAt: runtimeProviderEvidence?.scope === runtimeProviderScope ? runtimeProviderEvidence.connectedAt : 0,
    bindRuntimeProviderConnection,
    providerTestPassedForPersistedConfig: persistedProviderTestPassed,
    providerReadyForOnboarding: persistedProviderTestPassed,
    providerTestAttempted: Boolean(providerTestMessage.trim()),
    testAgentConnection: () => void runProviderTest("text"),
    editor: {
      runtimeLocked: Boolean(apiConfig?.runtimeLocked),
      contextWindow: [apiConfig?.contextWindowSource, apiConfig?.effectiveContextWindow, apiConfig?.contextWindow],
      prediction: {
        ...prediction,
        inputPredictionApiType: apiConfig?.api_type ?? apiConfig?.apiType ?? "auto",
        inputPredictionProvider: savedProvider,
        inputPredictionModelOptions: savedModels,
      },
      apiConnectionSaved: Boolean(apiConfig?.configured && apiConfig.provider === apiProvider
        || apiConfig?.savedProviderBaseUrls?.[apiProvider] !== undefined),
      api: {
        provider: apiProvider, apiKey, baseUrl: apiBaseUrl, model: apiModel, apiType,
        gateway: apiGateway, onGatewayChange: handleApiGatewayChange,
        savedResolvedApiType: matchesSavedApi ? apiConfig?.resolvedApiType : undefined,
        modelCapabilities: selectedModelCapabilities, capabilitySource: selectedModelCapabilitySource,
        thinkingLevel: apiThinkingLevel, reasoningVariants, keySaved: apiKeySaved,
        saving: savingApiConfig, models: editorModels, loadingModels, modelsError, testingProvider, providerTestMessage,
        ...vertexActions("api"),
        onLoadModels: () => void loadModels(),
        onTestProvider: runProviderTest,
        onProviderChange: handleProviderChange,
        onApiKeyChange: handleApiKeyChange,
        onBaseUrlChange: handleApiBaseUrlChange,
        onModelChange: handleApiModelChange,
        onProtocolAutoNegotiationChange: handleProtocolAutoNegotiationChange,
        onApiTypeChange: handleApiTypeChange,
        onThinkingLevelChange: handleApiThinkingLevelChange,
        onSubmit: saveApiProvider,
      },
      oauth: {
        apiProvider, apiModel, savingApiConfig, testingProvider, providerTestMessage,
        providerTestPassed: providerTestPassed && providerTestFingerprint === providerFingerprint({
          provider: apiProvider, baseUrl: apiBaseUrl, model: apiModel, apiType,
        }) && providerTestEndpoint === endpoint,
        onTestProvider: runProviderTest,
        onProviderConfigChanged: () => refresh(endpoint),
      },
      visionActive: Boolean(visionConfig?.configured && visionConfig.enabled),
      vision: {
        provider: visionProvider, apiKey: visionApiKey, baseUrl: visionBaseUrl, model: visionModel,
        gateway: visionGateway, onGatewayChange: handleVisionGatewayChange,
        apiType: visionApiType, onApiTypeChange: setVisionApiType,
        enabled: visionEnabled, saving: savingVisionConfig, configured: Boolean(visionConfig?.provider),
        ...vertexActions("vision"),
        keySaved: visionKeySaved,
        onProviderChange: handleVisionProviderChange,
        onApiKeyChange: setVisionApiKey,
        onBaseUrlChange: handleVisionBaseUrlChange,
        onModelChange: handleVisionModelChange,
        onEnabledChange: setVisionEnabled,
        onSubmit: saveVisionProfile,
        onClear: clearVisionProfile,
      },
    },
  };
}

export type ProviderEditor = ReturnType<typeof useProviderSettings>["editor"];

function providerFingerprint(config: { provider: string; baseUrl: string; model: string; apiType: ProviderApiType }): string {
  return [config.provider, config.baseUrl.trim(), config.model.trim(), config.apiType].join("\u001f");
}

function maskGatewayValues(gateway: ProviderGatewayConfig): ProviderGatewayConfig {
  return { mode: gateway.mode, headers: gateway.headers.map(({ name }) => ({ name, value: "" })) };
}

function publicGatewayScope(gateway?: ProviderGatewayConfig): string {
  return gateway ? [gateway.mode, ...gateway.headers.map(({ name }) => name)].join("\u001f") : "default";
}
