import { Card } from "../../components/ui/card";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Check, Loader2, LogIn, LogOut, RefreshCw, UserPlus } from "lucide-react";
import {
  activateChatGptOAuthModel,
  beginChatGptOAuthLogin,
  cancelChatGptOAuthLogin,
  fetchChatGptOAuthModels,
  fetchChatGptOAuthStatus,
  logoutChatGptOAuthAccount,
  type ChatGptOAuthModel,
  type ChatGptOAuthStatus,
} from "./api";
import { Badge } from "../../components/ui/badge";
import { Button } from "../../components/ui/button";
import { AppSelect } from "../../components/ui/app-select";
import { Switch } from "../../components/ui/switch";
import { ModelContextWindowSetting } from "../../components/settings/model-context-window-setting";

const STATUS_POLL_INTERVAL_MS = 2000;
const STATUS_POLL_LIMIT_MS = 5 * 60 * 1000;

type ChatGptOAuthSettingsProps = {
  credentialsLocked?: boolean;
  endpoint: string;
  runtimeConnected: boolean;
  apiProvider: string;
  apiModel: string;
  savingApiConfig: boolean;
  testingProvider: string;
  providerTestMessage: string;
  providerTestPassed: boolean;
  developerOptionsEnabled: boolean;
  onTestProvider: (capability: "text" | "structured" | "vision") => void;
  onProviderConfigChanged: () => Promise<void> | void;
  onActiveModelsChange?: (models: ChatGptOAuthModel[]) => void;
  contextWindowVisible?: boolean;
  contextWindowRefreshKey?: string;
};

export function ChatGptOAuthSettings({
  credentialsLocked = false,
  endpoint,
  runtimeConnected,
  apiProvider,
  apiModel,
  savingApiConfig,
  testingProvider,
  providerTestMessage,
  providerTestPassed,
  developerOptionsEnabled,
  onTestProvider,
  onProviderConfigChanged,
  onActiveModelsChange,
  contextWindowVisible = true,
  contextWindowRefreshKey,
}: ChatGptOAuthSettingsProps) {
  const { t } = useTranslation();
  const [status, setStatus] = useState<ChatGptOAuthStatus | null>(null);
  const [selectedAccountId, setSelectedAccountId] = useState("");
  const [models, setModels] = useState<ChatGptOAuthModel[]>([]);
  const [modelsAccountId, setModelsAccountId] = useState("");
  const [modelLoadFailed, setModelLoadFailed] = useState(false);
  const [selectedModel, setSelectedModel] = useState("");
  const [thinkingLevel, setThinkingLevel] = useState("");
  const [fastMode, setFastMode] = useState(false);
  const [busy, setBusy] = useState("");
  const [statusLoading, setStatusLoading] = useState(false);
  const [statusError, setStatusError] = useState("");
  const [modelsError, setModelsError] = useState("");
  const [actionError, setActionError] = useState("");
  const [notice, setNotice] = useState("");
  const [statusRefresh, setStatusRefresh] = useState(0);
  const statusController = useRef<AbortController | null>(null);
  const statusGeneration = useRef(0);
  const pollStopAt = useRef(0);
  const actionGeneration = useRef(0);
  const modelGeneration = useRef(0);
  const modelController = useRef<AbortController | null>(null);
  const modelLoadingAccountRef = useRef("");
  const selectedAccountRef = useRef(selectedAccountId);
  selectedAccountRef.current = selectedAccountId;

  const reloadStatus = useCallback(async (): Promise<ChatGptOAuthStatus | null> => {
    statusController.current?.abort();
    const controller = new AbortController();
    statusController.current = controller;
    const generation = ++statusGeneration.current;
    setStatusLoading(true);
    try {
      const next = await fetchChatGptOAuthStatus(endpoint, controller.signal);
      if (generation !== statusGeneration.current || controller.signal.aborted) {
        return null;
      }
      setStatus(next);
      setStatusError(next.error || "");
      return next;
    } catch (cause) {
      if (generation === statusGeneration.current && !controller.signal.aborted) {
        setStatusError(cause instanceof Error ? cause.message : String(cause));
      }
      return null;
    } finally {
      if (generation === statusGeneration.current) {
        setStatusLoading(false);
      }
    }
  }, [endpoint]);

  useEffect(() => {
    if (!runtimeConnected || !endpoint) {
      return undefined;
    }
    let disposed = false;
    let timer: number | undefined;
    const poll = async () => {
      const current = await reloadStatus();
      if (current?.pending && !pollStopAt.current) {
        pollStopAt.current = Date.now() + STATUS_POLL_LIMIT_MS;
      } else if (current && !current.pending) {
        pollStopAt.current = 0;
      }
      if (!disposed && current?.pending && Date.now() < pollStopAt.current) {
        timer = window.setTimeout(poll, STATUS_POLL_INTERVAL_MS);
      }
    };
    void poll();
    return () => {
      disposed = true;
      if (timer !== undefined) {
        window.clearTimeout(timer);
      }
      statusGeneration.current += 1;
      statusController.current?.abort();
    };
  }, [apiModel, apiProvider, endpoint, reloadStatus, runtimeConnected, statusRefresh]);

  useEffect(() => {
    actionGeneration.current += 1;
    modelGeneration.current += 1;
    modelController.current?.abort();
    modelController.current = null;
    setModels([]);
    setModelsAccountId("");
    setModelLoadFailed(false);
    setStatusError("");
    setModelsError("");
    setActionError("");
    setNotice("");
    modelLoadingAccountRef.current = "";
    setSelectedModel("");
    setBusy("");
    return () => {
      actionGeneration.current += 1;
      modelGeneration.current += 1;
      modelController.current?.abort();
      modelController.current = null;
    };
  }, [endpoint, runtimeConnected]);

  useEffect(() => {
    if (!status) {
      return;
    }
    if (status.accounts.some((account) => account.id === selectedAccountId)) {
      const account = status.accounts.find((item) => item.id === selectedAccountId);
      if (!account?.connected) {
        modelGeneration.current += 1;
        modelController.current?.abort();
        modelController.current = null;
        setModels([]);
        setModelsAccountId("");
        setModelLoadFailed(false);
        setModelsError("");
        setSelectedModel("");
        setBusy((current) => current === "models" ? "" : current);
      }
      return;
    }
    modelGeneration.current += 1;
    modelController.current?.abort();
    modelController.current = null;
    setModels([]);
    setSelectedModel("");
    setBusy((current) => current === "models" ? "" : current);
    const nextAccount = status.accounts.find((account) => account.id === status.activeAccountId)
      ?? status.accounts.find((account) => account.connected)
      ?? status.accounts[0];
    const nextId = nextAccount?.id ?? "";
    if (nextId !== selectedAccountId) {
      actionGeneration.current += 1;
      modelGeneration.current += 1;
      // The invalidated action can no longer clear its busy state in finally.
      setBusy("");
      setSelectedAccountId(nextId);
      setSelectedModel("");
      setModels([]);
      setModelsError("");
      setActionError("");
      setNotice("");
    }
  }, [selectedAccountId, status]);

  const selectedAccount = status?.accounts.find((account) => account.id === selectedAccountId);
  const activeAccount = status?.activeAccountId
    ? status.accounts.find((account) => account.id === status.activeAccountId)
    : undefined;
  const activeAccountId = activeAccount?.connected ? activeAccount.id : "";
  useEffect(() => {
    onActiveModelsChange?.(runtimeConnected && activeAccountId && modelsAccountId === activeAccountId ? models : []);
  }, [activeAccountId, models, modelsAccountId, onActiveModelsChange, runtimeConnected]);

  const activeModel = status?.activeModel || "";
  const activeThinkingLevel = status?.activeThinkingLevel || "";
  const selectedModelRecord = models.find((model) => model.id === selectedModel);
  const supportsFastMode = selectedModelRecord?.supportsFastMode === true;
  const activeFastMode = status?.activeFastMode === true;
  const reasoningLevels = selectedModelRecord?.supportedReasoningLevels ?? [];
  const active = Boolean(status?.activeAccountId && activeModel);
  const activeConnectionVerified = Boolean(
    active && apiProvider === "chatgpt" && providerTestPassed && activeAccount?.connected,
  );

  useEffect(() => {
    if (!selectedModel || !selectedModelRecord || !reasoningLevels.length) {
      setThinkingLevel("");
      return;
    }
    const supported = reasoningLevels.map((item) => item.effort);
    setThinkingLevel(() => {
      if (selectedModel === activeModel && activeThinkingLevel && supported.includes(activeThinkingLevel)) {
        return activeThinkingLevel;
      }
      return "";
    });
  }, [activeModel, activeThinkingLevel, reasoningLevels, selectedModel, selectedModelRecord]);

  useEffect(() => {
    setFastMode(supportsFastMode && selectedAccountId === activeAccountId && selectedModel === activeModel && activeFastMode);
  }, [activeAccountId, activeFastMode, activeModel, selectedAccountId, selectedModel, supportsFastMode]);

  // Commit the loading state before the new account's actions can be painted.
  useLayoutEffect(() => {
    const account = selectedAccount;
    if (
      !runtimeConnected
      || !account?.connected
      || modelsAccountId === account.id
      || modelLoadingAccountRef.current === account.id
    ) {
      return;
    }
    void loadModels(account.id);
  }, [modelsAccountId, runtimeConnected, selectedAccount?.connected, selectedAccount?.id]);

  function selectAccount(accountId: string) {
    actionGeneration.current += 1;
    modelGeneration.current += 1;
    modelController.current?.abort();
    modelController.current = null;
    setBusy((current) => current === "models" ? "" : current);
    selectedAccountRef.current = accountId;
    setSelectedAccountId(accountId);
    setModels([]);
    setModelsAccountId("");
    setModelLoadFailed(false);
    setSelectedModel("");
    setModelsError("");
    setActionError("");
    setNotice("");
  }

  async function runAction(action: string, operation: () => Promise<unknown>, successMessage?: string) {
    if (busy || !runtimeConnected) {
      return;
    }
    const generation = ++actionGeneration.current;
    setBusy(action);
    setActionError("");
    setNotice("");
    try {
      await operation();
      if (generation !== actionGeneration.current) {
        return;
      }
      if (successMessage) {
        setNotice(successMessage);
      }
      setStatusRefresh((current) => current + 1);
    } catch (cause) {
      if (generation === actionGeneration.current) {
        setActionError(cause instanceof Error ? cause.message : String(cause));
      }
    } finally {
      if (generation === actionGeneration.current) {
        setBusy((current) => current === action ? "" : current);
      }
    }
  }

  async function loadModels(accountId = selectedAccount?.id || "", currentStatus = status) {
    const account = currentStatus?.accounts.find((item) => item.id === accountId);
    if (!account?.connected || busy || !runtimeConnected || modelLoadingAccountRef.current === accountId) {
      return;
    }
    const generation = ++modelGeneration.current;
    const controller = new AbortController();
    modelController.current?.abort();
    modelController.current = controller;
    modelLoadingAccountRef.current = accountId;
    setBusy("models");
    setModelsError("");
    setNotice("");
    setModelLoadFailed(false);
    try {
      const response = await fetchChatGptOAuthModels(endpoint, accountId, controller.signal);
      if (generation !== modelGeneration.current || selectedAccountRef.current !== accountId) {
        return;
      }
      setModels(response.models);
      setModelsAccountId(accountId);
      setSelectedModel((current) => {
        if (
          status?.activeAccountId === accountId
          && activeModel
          && response.models.some((model) => model.id === activeModel)
        ) {
          return activeModel;
        }
        if (response.models.some((model) => model.id === current)) {
          return current;
        }
        return response.models[0]?.id ?? "";
      });
      if (response.models.length === 0) {
        setNotice(t("chatgptOAuth.noModels"));
      }
    } catch (cause) {
      if (generation === modelGeneration.current && !controller.signal.aborted) {
        setModelLoadFailed(true);
        setModelsError(cause instanceof Error ? cause.message : String(cause));
      }
    } finally {
      if (modelLoadingAccountRef.current === accountId) {
        modelLoadingAccountRef.current = "";
      }
      if (generation === modelGeneration.current) {
        modelController.current = null;
        setBusy((current) => current === "models" ? "" : current);
      }
    }
  }

  const displayedModels = modelsAccountId === selectedAccount?.id ? models : [];
  const activeModelOption = activeAccount?.id === selectedAccount?.id
    && activeModel
    && !displayedModels.some((model) => model.id === activeModel)
    ? { id: activeModel, name: activeModel }
    : null;
  const modelChoicesAvailable = displayedModels.length > 0 || Boolean(activeModelOption);

  async function logoutSelectedAccount() {
    if (!selectedAccount || busy || !runtimeConnected) {
      return;
    }
    const generation = ++actionGeneration.current;
    setBusy("logout");
    setActionError("");
    setNotice("");
    try {
      const result = await logoutChatGptOAuthAccount(endpoint, selectedAccount.id);
      if (generation !== actionGeneration.current) {
        return;
      }
      modelGeneration.current += 1;
      modelController.current?.abort();
      modelController.current = null;
      setModels([]);
      setSelectedModel("");
      if (!result.revoked) {
        setNotice(t("chatgptOAuth.logoutNotConfirmed"));
      }
      await onProviderConfigChanged();
      if (generation !== actionGeneration.current) {
        return;
      }
      setStatusRefresh((current) => current + 1);
    } catch (cause) {
      if (generation === actionGeneration.current) {
        setActionError(cause instanceof Error ? cause.message : String(cause));
      }
    } finally {
      if (generation === actionGeneration.current) {
        setBusy((current) => current === "logout" ? "" : current);
      }
    }
  }

  return (
    <Card as="section" className="p-4" data-chatgpt-oauth-panel>
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <div className="min-w-0 flex-1 basis-40">
          <h3 className="truncate text-sm font-semibold leading-5 tracking-normal text-foreground">{t("chatgptOAuth.title")}</h3>
        </div>
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          {active ? (
            <Badge data-chatgpt-active-badge tone={activeConnectionVerified ? "ok" : "warn"}>
              {activeAccount
                ? activeAccount.connected
                  ? t("chatgptOAuth.activeAccountModel", { account: activeAccount.email || activeAccount.label || activeAccount.id, model: activeModel })
                  : t("chatgptOAuth.disconnectedActiveAccountModel", { account: activeAccount.email || activeAccount.label || activeAccount.id, model: activeModel })
                : t("chatgptOAuth.activeAccountModel", { account: status?.activeAccountId, model: activeModel })}
            </Badge>
          ) : null}
          {status?.pending ? (
            <Badge tone="warn">{t("chatgptOAuth.pending")}</Badge>
          ) : null}
          <Button
            type="button"
            variant="outline"
            size="icon" className="shrink-0"
            data-chatgpt-refresh
            aria-label={t("provider.refreshModels")}
            data-app-tooltip={t("provider.refreshModels")}
            disabled={!runtimeConnected || statusLoading || Boolean(busy)}
            onClick={async () => {
              const next = await reloadStatus();
              if (next && selectedAccountRef.current) {
                await loadModels(selectedAccountRef.current, next);
              }
            }}
          >
            {statusLoading || busy === "models" ? <Loader2 className="h-4 w-4 animate-spin" /> : <RefreshCw className="h-4 w-4" />}
          </Button>
        </div>
      </div>
      {status?.pending ? (
        <div className="mt-2 text-xs text-muted-foreground" role="status">
          {activeConnectionVerified
            ? t("chatgptOAuth.pendingWithCurrentAccount")
            : t("chatgptOAuth.pendingDetails")}
        </div>
      ) : null}

      <div className="mt-4 grid gap-3">
        <label className="grid gap-2 text-sm font-medium text-muted-foreground">
          {t("chatgptOAuth.account")}
          <AppSelect
            value={selectedAccountId}
            onValueChange={(value) => selectAccount(value)}
            disabled={!runtimeConnected || Boolean(busy && busy !== "models")}
            className="w-full font-normal"
            options={[
              ...(!status?.accounts.length ? [{ value: "", label: t("chatgptOAuth.noAccounts") }] : []),
              ...(status?.accounts.map((account) => ({ value: account.id, label: account.email || account.label || account.id })) ?? []),
            ]}
          />
        </label>

        <div className="grid min-w-0 gap-2 sm:grid-cols-2 md:grid-cols-3">
          <Button
            type="button"
            variant="outline"
            className="w-full"
            disabled={credentialsLocked || !runtimeConnected || Boolean(busy) || Boolean(status?.pending) || savingApiConfig}
            onClick={() => void runAction(
              "login",
              () => beginChatGptOAuthLogin(
                endpoint,
                status?.accounts.some((account) => account.id === selectedAccountId)
                  ? selectedAccountId
                  : "",
              ),
            )}
          >
            {busy === "login" ? <Loader2 className="h-4 w-4 animate-spin" /> : <LogIn className="h-4 w-4" />}
            {selectedAccount?.connected ? t("chatgptOAuth.relogin") : t("chatgptOAuth.continue")}
          </Button>
          <Button
            type="button"
            variant="outline"
            className="w-full"
            disabled={credentialsLocked || !runtimeConnected || Boolean(busy) || Boolean(status?.pending) || savingApiConfig}
            onClick={() => void runAction(
              "login",
              () => beginChatGptOAuthLogin(endpoint, ""),
            )}
          >
            <UserPlus className="h-4 w-4" />
            {t("chatgptOAuth.addAnotherAccount")}
          </Button>
          {status?.pending ? (
            <Button
              type="button"
              variant="outline"
              className="w-full"
              disabled={Boolean(busy) || !runtimeConnected}
              onClick={() => void runAction("cancel", () => cancelChatGptOAuthLogin(endpoint))}
            >
              {t("chatgptOAuth.cancel")}
            </Button>
          ) : null}
          {selectedAccount ? (
            <Button
              type="button"
              variant="outline"
              className="w-full"
              disabled={credentialsLocked || Boolean(busy) || !runtimeConnected}
              onClick={() => void logoutSelectedAccount()}
            >
              {busy === "logout" ? <Loader2 className="h-4 w-4 animate-spin" /> : <LogOut className="h-4 w-4" />}
              {selectedAccount.connected ? t("chatgptOAuth.logout") : t("chatgptOAuth.removeAccount")}
            </Button>
          ) : null}
        </div>

        <div className="grid min-w-0 gap-2 sm:grid-cols-[minmax(0,1fr)_auto_auto] sm:items-end">
          <label className="grid min-w-0 flex-1 gap-2 text-sm font-medium text-muted-foreground">
            {t("chatgptOAuth.model")}
            <AppSelect
              value={selectedModel}
              onValueChange={(value) => {
                setSelectedModel(value);
                setActionError("");
                setNotice("");
              }}
              disabled={Boolean(busy) || !modelChoicesAvailable}
              data-chatgpt-model-select
              className="w-full font-normal"
              options={[
                ...(!modelChoicesAvailable ? [{
                  value: "",
                  label: busy === "models"
                    ? t("chatgptOAuth.modelsLoading")
                    : !selectedAccount
                      ? t("chatgptOAuth.modelsNoAccount")
                      : !selectedAccount.connected
                        ? t("chatgptOAuth.modelsDisconnected")
                        : modelLoadFailed
                          ? t("chatgptOAuth.modelsLoadFailed")
                          : t("chatgptOAuth.modelsNoResults"),
                }] : []),
                ...(activeModelOption ? [{ value: activeModelOption.id, label: activeModelOption.name }] : []),
                ...displayedModels.map((model) => ({ value: model.id, label: model.name || model.id })),
              ]}
            />
          </label>
          {reasoningLevels.length ? (
            <label className="grid min-w-0 gap-2 text-sm font-medium text-muted-foreground">
              {t("provider.reasoningEffort")}
              <AppSelect
                value={thinkingLevel}
                onValueChange={(value) => {
                  setThinkingLevel(value);
                  setActionError("");
                  setNotice("");
                }}
                disabled={Boolean(busy) || !modelChoicesAvailable}
                data-chatgpt-reasoning-select
                className="w-full font-normal"
                options={[
                  { value: "", label: t("chatgptOAuth.reasoningSelect") },
                  ...reasoningLevels.map((variant) => ({ value: variant.effort, label: t(`provider.reasoning_${variant.effort}`, variant.effort) })),
                ]}
              />
            </label>
          ) : null}
          <Button
            type="button"
            className="w-full sm:w-auto"
            disabled={!runtimeConnected || !selectedAccount?.connected || !selectedModel || Boolean(busy) || savingApiConfig || (reasoningLevels.length > 0 && !thinkingLevel)}
            onClick={() => void runAction(
              "activate",
              async () => {
                await activateChatGptOAuthModel(endpoint, selectedAccountId, selectedModel, thinkingLevel, supportsFastMode ? fastMode : undefined);
                await onProviderConfigChanged();
              },
              t("chatgptOAuth.activated"),
            )}
          >
            {busy === "activate" ? <Loader2 className="h-4 w-4 animate-spin" /> : <Check className="h-4 w-4" />}
            {t("chatgptOAuth.activate")}
          </Button>
          {apiProvider === "chatgpt" ? (
            <Button
              type="button"
              variant="outline"
              className="w-full"
              disabled={!runtimeConnected || !active || Boolean(busy) || Boolean(testingProvider) || savingApiConfig}
              onClick={() => onTestProvider("text")}
            >
              {testingProvider === "text" ? <Loader2 className="h-4 w-4 animate-spin" /> : <Check className="h-4 w-4" />}
              {t("chatgptOAuth.testConnection")}
            </Button>
          ) : null}
        </div>

        {contextWindowVisible && selectedAccount?.connected ? <ModelContextWindowSetting endpoint={endpoint}
          provider="chatgpt" model={selectedModel || (selectedAccountId === activeAccountId ? activeModel : "")}
          runtimeConnected={runtimeConnected} refreshKey={contextWindowRefreshKey} catalogItem={selectedModelRecord} /> : null}
        {supportsFastMode ? (
          <label className="flex items-center justify-between gap-4 text-sm text-muted-foreground">
            <span className="grid gap-1">
              <span className="font-medium">{t("chatgptOAuth.fastMode")}</span>
              <span className="text-xs">{t("chatgptOAuth.fastModeHint")}</span>
            </span>
            <Switch aria-label={t("chatgptOAuth.fastMode")} checked={fastMode}
              disabled={Boolean(busy) || !modelChoicesAvailable || savingApiConfig}
              onChange={(event) => {
                setFastMode(event.currentTarget.checked);
                setActionError("");
                setNotice("");
              }} />
          </label>
        ) : null}
        {!runtimeConnected ? <div className="text-xs text-muted-foreground">{t("provider.coreDisconnectedModels")}</div> : null}
        {apiProvider === "chatgpt" && providerTestMessage ? (
          <div aria-live="polite" className="text-xs text-muted-foreground">
            {providerTestPassed ? t("chatgptOAuth.testConnectionSucceeded") : t("chatgptOAuth.testConnectionNeedsRetest")}
            {developerOptionsEnabled ? <span className="ml-1">{providerTestMessage}</span> : null}
          </div>
        ) : null}
        {Array.from(new Set([actionError, modelsError, statusError].filter(Boolean))).map((message) => (
          <div key={message} role="alert" className="text-xs text-destructive/80">{message}</div>
        ))}
        {notice ? <div aria-live="polite" className="text-xs text-muted-foreground">{notice}</div> : null}
      </div>
    </Card>
  );
}
