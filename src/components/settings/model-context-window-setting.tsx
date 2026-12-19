import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { fetchModelContextWindow, updateModelContextWindow, type ModelContextWindow } from "../../lib/api";
import { advertisedContextWindow, type ContextModelInfo } from "../../lib/context-compaction";
import { Button } from "../ui/button";
import { Input } from "../ui/input";

type ModelContextWindowSettingProps = {
  endpoint: string;
  provider: string;
  model: string;
  runtimeConnected: boolean;
  refreshKey?: string;
  catalogItem?: ContextModelInfo;
};

export function ModelContextWindowSetting(props: ModelContextWindowSettingProps) {
  const model = props.model.trim();
  if (!model) return null;
  return <ModelContextWindowEditor key={JSON.stringify([props.endpoint, props.provider, model])} {...props} model={model} />;
}

function ModelContextWindowEditor({ endpoint, provider, model, runtimeConnected, refreshKey, catalogItem }: ModelContextWindowSettingProps) {
  const { t } = useTranslation();
  const [saved, setSaved] = useState<ModelContextWindow>();
  const [draft, setDraft] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const read = useRef<AbortController>();
  const writing = useRef(false);
  const connected = runtimeConnected && Boolean(endpoint);

  useEffect(() => {
    if (!connected || writing.current) return;
    const controller = new AbortController();
    read.current = controller;
    void fetchModelContextWindow(endpoint, provider, model, controller.signal).then((result) => {
      if (!controller.signal.aborted) {
        setSaved(result);
        setError("");
      }
    }).catch((cause: unknown) => {
      if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : String(cause));
    });
    return () => controller.abort();
  }, [connected, endpoint, provider, model, refreshKey, catalogItem]);

  async function save(value: string | null) {
    if (writing.current) return;
    writing.current = true;
    read.current?.abort();
    setSaving(true);
    setError("");
    try {
      setSaved(await updateModelContextWindow(endpoint, provider, model, value));
      setDraft(null);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      writing.current = false;
      setSaving(false);
    }
  }

  // The loaded catalog belongs to the current editor credentials. The status
  // endpoint only knows the saved connection and per-model user override.
  const advertised = advertisedContextWindow(catalogItem);
  const display = advertised && saved && saved.userContextWindow == null
    ? { contextWindow: String(advertised), contextWindowSource: "official" } : saved;
  const value = draft?.trim() ?? "";
  const valid = /^0*[1-9][0-9]*$/.test(value);
  const canSave = connected && !saving && draft !== null && valid && value !== saved?.userContextWindow;
  return (
    <div className="grid gap-2" data-model-context-window>
      <label className="grid gap-2 text-sm font-medium text-muted-foreground">
        {t("provider.contextWindow")}
        <Input
          type="text"
          inputMode="numeric"
          spellCheck={false}
          value={draft ?? display?.contextWindow ?? ""}
          aria-label={t("provider.contextWindowInput")}
          aria-invalid={draft !== null && !valid || undefined}
          disabled={!connected || saving}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter") {
              event.preventDefault();
              if (canSave) void save(value);
            }
          }}
        />
      </label>
      <div className="flex flex-wrap gap-2">
        <Button type="button" variant="outline" disabled={!canSave} onClick={() => void save(value)}>
          {t("provider.contextWindowSave")}
        </Button>
        <Button type="button" variant="ghost" disabled={!connected || saving || saved?.userContextWindow == null} onClick={() => void save(null)}>
          {t("provider.contextWindowAuto")}
        </Button>
      </div>
      <div className="text-xs text-muted-foreground" role="status">
        {display ? t("provider.contextWindowHint", {
          value: display.contextWindow, source: t(`provider.contextWindowSource_${display.contextWindowSource}`),
        }) : !error && connected ? t("common.loading") : t("provider.contextWindowUnknown")}
      </div>
      {draft !== null && !valid ? <div className="text-xs text-destructive" role="alert">{t("provider.contextWindowInvalid")}</div> : null}
      {error ? <div className="text-xs text-destructive" role="alert">{error}</div> : null}
    </div>
  );
}
