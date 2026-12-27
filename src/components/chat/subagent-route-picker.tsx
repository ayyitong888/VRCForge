import { Bot, ChevronDown, Loader2, RotateCcw } from "lucide-react";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  fetchChatGptOAuthModels,
  fetchChatGptOAuthStatus,
  getCachedChatGptOAuthComposerCatalog,
} from "../../features/chatgpt-oauth/api";
import { fetchProviderModels, fetchReasoningVariants, type ProviderApiType, type SubAgentRoute } from "../../lib/api";
import { catalogReasoningOptions } from "../../lib/provider-protocol-options";
import { normalizeSubAgentRoute, SUB_AGENT_PROVIDERS } from "../../lib/agent-mode";
import { formatSubAgentRouteLabel } from "../../lib/subagent-ui";
import { cn } from "../../lib/utils";
import { AppSelect } from "../ui/app-select";
import { Button } from "../ui/button";
import { Input } from "../ui/input";

type RouteModelOption = {
  id: string;
  label: string;
  reasoningEfforts?: string[];
};

const modelCatalogCache = new Map<string, RouteModelOption[]>();
const reasoningCache = new Map<string, string[]>();

export function SubAgentRoutePicker({
  route,
  onChange,
  endpoint = "",
  mainProvider,
  mainModel,
  credentialFingerprint = "",
  savedProviderBaseUrls,
  savedCustomApiType,
  disabled = false,
  compact = false,
}: {
  route?: SubAgentRoute;
  onChange: (route: SubAgentRoute | undefined) => void;
  endpoint?: string;
  mainProvider: string;
  mainModel: string;
  credentialFingerprint?: string;
  savedProviderBaseUrls?: Record<string, string>;
  savedCustomApiType?: ProviderApiType;
  disabled?: boolean;
  compact?: boolean;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [loadingModels, setLoadingModels] = useState(false);
  const [models, setModels] = useState<RouteModelOption[]>([]);
  const [variantLevels, setVariantLevels] = useState<string[]>([]);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const popoverRef = useRef<HTMLDivElement>(null);
  const popoverId = useId();

  const normalizedRoute = useMemo(() => normalizeSubAgentRoute(route), [route]);
  const effectiveProvider = normalizedRoute?.provider || mainProvider || "";
  const effectiveModel = normalizedRoute?.model || mainModel;
  const baseUrl = savedProviderBaseUrls?.[effectiveProvider] || "";
  const apiType = effectiveProvider === "custom" ? savedCustomApiType : undefined;
  const scopeKey = JSON.stringify([endpoint, effectiveProvider, baseUrl, credentialFingerprint, apiType]);

  useEffect(() => {
    if (!open) return;
    const handlePointerDown = (event: PointerEvent) => {
      const target = event.target as Node | null;
      if (!target) return;
      if (triggerRef.current?.contains(target) || popoverRef.current?.contains(target)) return;
      if (target instanceof Element && target.closest("[role='listbox']")) return;
      setOpen(false);
    };
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    document.addEventListener("pointerdown", handlePointerDown, true);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("pointerdown", handlePointerDown, true);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [open]);

  useEffect(() => {
    if (!open || !effectiveProvider) {
      return;
    }
    const cached = modelCatalogCache.get(scopeKey);
    if (cached) {
      setModels(cached);
      setLoadingModels(false);
      return;
    }
    if (effectiveProvider === "chatgpt" && endpoint && credentialFingerprint) {
      const localCached = getCachedChatGptOAuthComposerCatalog(endpoint, credentialFingerprint);
      if (localCached?.catalog.models.length) {
        const mapped = localCached.catalog.models.map((item) => ({
          id: item.id,
          label: item.id,
          reasoningEfforts: item.supportedReasoningLevels?.map((level) => level.effort).filter(Boolean),
        }));
        modelCatalogCache.set(scopeKey, mapped);
        setModels(mapped);
        setLoadingModels(false);
        return;
      }
    }
    if (!endpoint) {
      setModels([]);
      setLoadingModels(false);
      return;
    }
    let cancelled = false;
    setModels([]);
    setLoadingModels(true);
    const controller = new AbortController();
    const load = async () => {
      try {
        if (effectiveProvider === "chatgpt") {
          const status = await fetchChatGptOAuthStatus(endpoint, controller.signal);
          const accountId = status.activeAccountId;
          if (!accountId || !status.accounts.some((account) => account.id === accountId && account.connected)) return [];
          const payload = await fetchChatGptOAuthModels(endpoint, accountId, controller.signal);
          return (payload.models || []).map((item) => ({
            id: item.id,
            label: item.name || item.id,
            reasoningEfforts: item.supportedReasoningLevels?.map((level) => level.effort).filter(Boolean),
          }));
        }
        const payload = await fetchProviderModels(endpoint, {
          provider: effectiveProvider,
          api_key: "",
          base_url: baseUrl,
          api_type: apiType,
          model: effectiveModel || undefined,
        });
        return (payload.models || []).map((item) => ({
          id: item.id,
          label: item.label || item.id,
          reasoningEfforts: catalogReasoningOptions(item),
        }));
      } catch {
        return [];
      }
    };
    void load().then((loaded) => {
      if (cancelled) return;
      if (loaded.length) modelCatalogCache.set(scopeKey, loaded);
      setModels(loaded);
      setLoadingModels(false);
    });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [open, endpoint, effectiveProvider, effectiveModel, baseUrl, credentialFingerprint, scopeKey, apiType]);

  const selectedModelInfo = useMemo(
    () => models.find((item) => item.id === effectiveModel),
    [models, effectiveModel],
  );
  const catalogEfforts = selectedModelInfo?.reasoningEfforts;

  useEffect(() => {
    if (!open || !endpoint || !effectiveProvider || effectiveProvider === "chatgpt" || !effectiveModel || catalogEfforts !== undefined) {
      setVariantLevels([]);
      return;
    }
    const key = JSON.stringify([scopeKey, effectiveModel]);
    const cached = reasoningCache.get(key);
    if (cached) {
      setVariantLevels(cached);
      return;
    }
    let cancelled = false;
    setVariantLevels([]);
    void fetchReasoningVariants(endpoint, { provider: effectiveProvider, model: effectiveModel, api_type: apiType })
      .then((descriptor) => {
        if (cancelled) return;
        const levels = (descriptor.variants || [])
          .map((variant) => variant.level)
          .filter((level): level is string => Boolean(level && level !== "default"));
        reasoningCache.set(key, levels);
        setVariantLevels(levels);
      })
      .catch(() => {
        if (!cancelled) setVariantLevels([]);
      });
    return () => {
      cancelled = true;
    };
  }, [open, endpoint, effectiveProvider, effectiveModel, catalogEfforts, scopeKey, apiType]);

  const thinkingOptions = useMemo(() => {
    const merged = catalogEfforts ?? variantLevels;
    return [...new Set(merged.filter((level) => level && level !== "default"))];
  }, [catalogEfforts, variantLevels]);

  const summary = formatSubAgentRouteLabel(effectiveProvider, normalizedRoute?.model) || t("subagent.routeFollowMain");
  const effort = normalizedRoute?.thinkingLevel;
  const effortLabel = effort ? t("provider.reasoning_" + effort, effort) : t("subagent.inheritEffort");
  const providerOptions = useMemo(() => [
    { value: "", label: t("subagent.routeFollowMain") },
    ...SUB_AGENT_PROVIDERS.map((provider) => ({
      value: provider.value,
      label: provider.labelKey ? t(provider.labelKey) : provider.label,
    })),
  ], [t]);
  const modelOptions = useMemo(() => {
    if (!models.length) return [];
    const customModel = normalizedRoute?.model && !models.some((item) => item.id === normalizedRoute.model)
      ? [{ value: normalizedRoute.model, label: normalizedRoute.model }]
      : [];
    return [
      { value: "", label: t("subagent.routeFollowMain") },
      ...customModel,
      ...models.map((item) => ({ value: item.id, label: item.label || item.id })),
    ];
  }, [models, normalizedRoute?.model, t]);
  const thinkingSelectOptions = useMemo(() => [
    {
      value: "",
      label: thinkingOptions.length || catalogEfforts === undefined ? t("subagent.routeThinkingDefault") : t("subagent.routeThinkingUnsupported"),
    },
    ...(thinkingOptions.length ? [{ value: "default", label: t("provider.reasoning_default") }] : []),
    ...(effort && effort !== "default" && !thinkingOptions.includes(effort)
      ? [{ value: effort, label: t("provider.reasoningUnsupported", { level: effort }), disabled: true }]
      : []),
    ...thinkingOptions.map((level) => ({
      value: level,
      label: t(`provider.reasoning_${level}`, level),
    })),
  ], [thinkingOptions, catalogEfforts, effort, t]);

  const updateRoute = (patch: Partial<SubAgentRoute>) => {
    onChange(normalizeSubAgentRoute({
      ...normalizedRoute,
      ...patch,
    }));
  };

  return (
    <div className="relative ml-auto inline-flex min-w-0 max-w-full items-center">
      <button
        ref={triggerRef}
        type="button"
        disabled={disabled}
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-controls={open ? popoverId : undefined}
        onClick={() => setOpen((current) => !current)}
        data-subagent-route-trigger
        data-subagent-route-configured={normalizedRoute ? "true" : "false"}
        data-app-tooltip={[t("subagent.routeTitle"), effectiveProvider, effectiveModel, effortLabel].filter(Boolean).join(" · ")}
        className={cn(
          "inline-flex h-7 min-w-0 max-w-[22rem] items-center gap-1.5 rounded-md border border-border/60 bg-muted/40 px-2 text-xs text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50",
          normalizedRoute && "border-primary/35 bg-primary/10 text-primary hover:bg-primary/15 hover:text-primary",
          compact && "max-w-[18rem]",
        )}
      >
        <Bot className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        <span className="shrink-0 font-medium">{t("subagent.executor")}</span>
        <span className="min-w-0 truncate">{summary}</span>
        <span className="shrink-0 text-xs">{effortLabel}</span>
        <ChevronDown className="h-3 w-3 shrink-0 opacity-75" aria-hidden="true" />
      </button>
      {open ? (
        <div
          ref={popoverRef}
          id={popoverId}
          role="dialog"
          aria-label={t("subagent.routeTitle")}
          data-subagent-route-popover
          className="absolute bottom-9 right-0 z-30 w-80 max-w-[calc(100vw-2rem)] space-y-3 rounded-xl border border-border bg-card p-3 shadow-panel"
        >
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs font-medium text-foreground">{t("subagent.routeTitle")}</span>
            <Button
              type="button"
              variant="ghost"
              size="xs"
              disabled={!normalizedRoute}
              onClick={() => onChange(undefined)}
              data-subagent-route-clear
            >
              <RotateCcw className="h-3 w-3" aria-hidden="true" />
              {t("subagent.routeClear")}
            </Button>
          </div>
          <p className="text-xs text-muted-foreground">{t("subagent.routeScope")}</p>
          <div className="space-y-2.5 text-xs">
            <div className="space-y-1">
              <label className="block text-muted-foreground">{t("subagent.routeProvider")}</label>
              <AppSelect
                value={normalizedRoute?.provider || ""}
                options={providerOptions}
                onValueChange={(value) => {
                  onChange(normalizeSubAgentRoute(value ? { provider: value } : undefined));
                }}
                className="h-8 w-full text-xs"
                data-subagent-route-provider
              />
            </div>
            <div className="space-y-1">
              <div className="flex items-center justify-between">
                <label className="block text-muted-foreground">{t("subagent.routeModel")}</label>
                {loadingModels ? <Loader2 className="h-3 w-3 animate-spin text-muted-foreground" aria-hidden="true" /> : null}
              </div>
              {modelOptions.length > 0 ? (
                <AppSelect
                  value={normalizedRoute?.model || ""}
                  options={modelOptions}
                  onValueChange={(value) => {
                    const nextModelInfo = models.find((item) => item.id === (value || mainModel));
                    const nextSupported = nextModelInfo?.reasoningEfforts;
                    const keepThinking = effort === "default" || (effort && nextSupported?.includes(effort));
                    updateRoute({
                      model: value || undefined,
                      thinkingLevel: keepThinking ? normalizedRoute?.thinkingLevel : undefined,
                    });
                  }}
                  className="h-8 w-full text-xs"
                  data-subagent-route-model
                />
              ) : (
                <Input
                  value={normalizedRoute?.model || ""}
                  onChange={(event) => updateRoute({ model: event.target.value || undefined, thinkingLevel: undefined })}
                  placeholder={loadingModels ? t("subagent.routeLoadingModels") : t("subagent.routeModelPlaceholder")}
                  className="h-8 text-xs"
                  spellCheck={false}
                  autoCorrect="off"
                  autoCapitalize="off"
                  data-subagent-route-model
                />
              )}
            </div>
            <div className="space-y-1">
              <label className="block text-muted-foreground">{t("subagent.routeThinking")}</label>
              <AppSelect
                value={normalizedRoute?.thinkingLevel || ""}
                options={thinkingSelectOptions}
                disabled={!thinkingOptions.length && !normalizedRoute?.thinkingLevel}
                onValueChange={(value) => updateRoute({ thinkingLevel: value || undefined })}
                className="h-8 w-full text-xs"
                data-subagent-route-thinking
              />
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}
