import { Card } from "../../components/ui/card";
import { ChevronDown, Eye, Sparkles } from "lucide-react";
import type { ProviderEditor } from "./use-provider-settings";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { fetchReasoningVariants } from "../../lib/api";
import { cn } from "../../lib/utils";
import { Badge } from "../../components/ui/badge";
import { Button } from "../../components/ui/button";
import { InputPredictionModelSetting } from "../../components/settings/input-prediction-model-setting";
import { ProviderSetup, VisionProfileSetup } from "../../components/settings/provider-settings";
import { ChatGptOAuthSettings } from "../chatgpt-oauth/settings";
import type { ChatGptOAuthModel } from "../chatgpt-oauth/api";
import { AppSelect } from "../../components/ui/app-select";

import type { ModelSettingsPanel } from "../../components/settings/settings-workspace";

type Props = {
  active: boolean;
  visibleProvider: ModelSettingsPanel;
  setProviderPanel: (panel: ModelSettingsPanel) => void;
  endpoint: string;
  developerOptionsEnabled: boolean;
  runtimeConnected: boolean;
  editor: ProviderEditor;
  chatRunSending: boolean;
  contextLimit?: number;
};

export function ModelsSettingsSection({
  active, visibleProvider, setProviderPanel, endpoint, developerOptionsEnabled,
  runtimeConnected, editor, chatRunSending, contextLimit,
}: Props) {
  const { api, oauth, vision, visionActive } = editor;
  const {
    inputPredictionModel, effectiveInputPredictionModel, inputPredictionApiType,
    inputPredictionReasoningEffort, onInputPredictionReasoningChange, inputPredictionProvider,
    inputPredictionModelOptions, onSaveInputPredictionModel,
  } = editor.prediction;
  const providerConfigurationLocked = chatRunSending || editor.runtimeLocked;
  const contextWindowRefreshKey = JSON.stringify([...editor.contextWindow, contextLimit]);
  const { t } = useTranslation();
  const [activeChatGptModels, setActiveChatGptModels] = useState<ChatGptOAuthModel[]>([]);
  const completionProvider = inputPredictionProvider;
  const completionModelOptions = completionProvider === "chatgpt"
    ? activeChatGptModels.map(({ id, name }) => ({ id, label: name }))
    : inputPredictionModelOptions;
  const completionApiModel = inputPredictionModelOptions.find(({ id }) => id === effectiveInputPredictionModel);
  const completionCatalogEfforts = completionApiModel?.reasoningEfforts;
  const completionReasoningScope = JSON.stringify([endpoint, completionProvider, effectiveInputPredictionModel, inputPredictionApiType]);
  const [completionVariants, setCompletionVariants] = useState<{ scope: string; efforts: string[] }>();
  useEffect(() => {
    if (!active || !runtimeConnected || completionProvider === "chatgpt"
      || !effectiveInputPredictionModel || completionCatalogEfforts !== undefined) return;
    let current = true;
    void fetchReasoningVariants(endpoint, {
      provider: completionProvider, model: effectiveInputPredictionModel, api_type: inputPredictionApiType,
    }).then(({ variants }) => {
      if (current) setCompletionVariants({ scope: completionReasoningScope, efforts: variants.map(({ key }) => key) });
    }).catch(() => undefined);
    return () => { current = false; };
  }, [active, completionCatalogEfforts, completionProvider, completionReasoningScope, effectiveInputPredictionModel,
    endpoint, inputPredictionApiType, runtimeConnected]);
  const completionReasoningOptions = completionProvider === "chatgpt"
    ? activeChatGptModels.find(({ id }) => id === effectiveInputPredictionModel)?.supportedReasoningLevels?.map(({ effort }) => effort) ?? []
    : completionCatalogEfforts !== undefined
      ? [...new Set([...(completionApiModel?.reasoningDisabledSupported ? ["none"] : []), ...completionCatalogEfforts])]
      : completionVariants?.scope === completionReasoningScope ? completionVariants.efforts : [];
  if (!active) return null;
  return (
    <section className="pb-6">
      <h1 className="text-xl font-semibold text-foreground">{t("settings.modelProvider")}</h1>
      <p className="mt-1 text-sm text-muted-foreground">{t("settings.providerDesc")}</p>
      {providerConfigurationLocked ? <p role="status" className="mt-2 text-sm text-muted-foreground">{t("provider.runtimeConfigLocked")}</p> : null}
      <div className="mt-4 flex w-fit max-w-full flex-wrap gap-1 rounded-lg border border-border bg-muted/40 p-1" role="group" aria-label={t("settings.modelProvider")}>
        {(["subscription", "api"] as const).map((panel) => (
          <Button
            key={panel}
            type="button"
            variant="ghost"
            aria-pressed={visibleProvider === panel}
            aria-controls={panel === "subscription" ? "subscription-model-settings" : "api-model-settings"}
            onClick={() => setProviderPanel(panel)}
            className={cn(
              "h-auto min-h-9 min-w-0 whitespace-normal px-3 py-1.5 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
              visibleProvider === panel
                ? "bg-card font-medium text-foreground shadow-sm hover:bg-card"
                : "text-muted-foreground hover:bg-transparent hover:text-foreground",
            )}
          >
            {t(panel === "subscription" ? "chatgptOAuth.title" : "provider.apiProvider")}
          </Button>
        ))}
      </div>
      <div className="mt-4 min-w-0">
        <div id="subscription-model-settings" data-settings-panel="account" hidden={visibleProvider !== "subscription"}
          data-onboarding-provider={visibleProvider === "subscription" && api.provider === "chatgpt" ? "connection" : undefined}>
          <ChatGptOAuthSettings
            credentialsLocked={providerConfigurationLocked}
            endpoint={endpoint}
            runtimeConnected={runtimeConnected}
            {...oauth}
            developerOptionsEnabled={developerOptionsEnabled}
            onActiveModelsChange={setActiveChatGptModels}
            contextWindowVisible={visibleProvider === "subscription"}
            contextWindowRefreshKey={contextWindowRefreshKey}
          />
        </div>
        <div id="api-model-settings" data-settings-panel="api" hidden={visibleProvider !== "api"}>
          {visibleProvider === "api" ? (
            <ProviderSetup
              endpoint={endpoint}
              {...api}
              vertexAccountSaving={api.vertexAccountSaving || providerConfigurationLocked}
              credentialsLocked={providerConfigurationLocked && (editor.apiConnectionSaved || api.keySaved)}
              contextWindowRefreshKey={contextWindowRefreshKey}
              runtimeConnected={runtimeConnected}
              providerPickerOnly={api.provider === "chatgpt"}
            />
          ) : null}
        </div>
      </div>
      <Card as="details" className="group mt-6 px-4" data-settings-panel="vision">
        <summary className="flex min-w-0 cursor-pointer list-none flex-wrap items-center gap-2 rounded-md py-3 text-sm font-semibold focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring [&::-webkit-details-marker]:hidden">
          <Eye className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden="true" />
          <span>{t("settings.visionProfile")}</span>
          <Badge tone={visionActive ? "ok" : "muted"} className="h-6 shrink-0">
            {t(visionActive ? "vision.statusActive" : "settings.visionUsesChatModel")}
          </Badge>
          <ChevronDown className="ml-auto h-4 w-4 shrink-0 text-muted-foreground transition-transform duration-150 ease-out-quart group-open:rotate-180" aria-hidden="true" />
        </summary>
        <div className="border-t border-border py-4">
          <p className="mb-4 text-sm text-muted-foreground">{t("settings.visionProfileDesc")}</p>
          <VisionProfileSetup {...vision} vertexAccountSaving={vision.vertexAccountSaving || providerConfigurationLocked} runtimeConnected={runtimeConnected} />
        </div>
      </Card>
      <Card as="details" className="group mt-3 px-4" data-settings-panel="input-prediction-model">
        <summary className="flex min-w-0 cursor-pointer list-none flex-wrap items-center gap-2 rounded-md py-3 text-sm font-semibold focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring [&::-webkit-details-marker]:hidden">
          <Sparkles className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden="true" />
          <span>{t("settings.inputPredictionModel")}</span>
          <Badge tone={inputPredictionModel ? "ok" : "muted"} className="h-6 min-w-0 max-w-full">
              <span className="truncate" data-app-tooltip={inputPredictionModel || undefined}>
              {inputPredictionModel || t("settings.inputPredictionModelDefault")}
            </span>
          </Badge>
          <ChevronDown className="ml-auto h-4 w-4 shrink-0 text-muted-foreground transition-transform duration-150 ease-out-quart group-open:rotate-180" aria-hidden="true" />
        </summary>
        <div className="border-t border-border py-4">
          <p id="settings-input-prediction-model-description" className="mb-4 text-sm text-muted-foreground">
            {t("settings.inputPredictionModelDesc")}
          </p>
          <InputPredictionModelSetting
            key={completionReasoningScope}
            endpoint={endpoint}
            provider={completionProvider}
            savedModel={inputPredictionModel}
            models={completionModelOptions}
            connected={runtimeConnected}
            onSave={onSaveInputPredictionModel}
          />
          <label className="mb-2 mt-4 block text-sm font-medium" htmlFor="settings-input-prediction-reasoning">
            {t("provider.reasoningEffort")}
          </label>
          <AppSelect
            id="settings-input-prediction-reasoning"
            value={completionReasoningOptions.includes(inputPredictionReasoningEffort) ? inputPredictionReasoningEffort : ""}
            onValueChange={(value) => onInputPredictionReasoningChange(value)}
            disabled={!completionReasoningOptions.length}
            className="w-full"
            options={[
              { value: "", label: t("settings.inputPredictionReasoningDefault") },
              ...completionReasoningOptions.map((level) => ({ value: level, label: t(`provider.reasoning_${level}`, { defaultValue: level }) })),
            ]}
          />
        </div>
      </Card>
    </section>
  );
}
