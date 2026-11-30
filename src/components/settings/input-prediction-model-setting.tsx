import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { validateInputPredictionModel } from "../../lib/api/input-prediction";
import { AppSelect } from "../ui/app-select";
import { Button } from "../ui/button";
import { Input } from "../ui/input";

export function InputPredictionModelSetting({
  endpoint, provider, savedModel, models, connected, onSave,
}: {
  endpoint: string;
  provider: string;
  savedModel: string;
  models: readonly { id: string; label?: string }[];
  connected: boolean;
  onSave: (model: string) => void;
}) {
  const { t } = useTranslation();
  const [draft, setDraft] = useState(savedModel);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => pending.current?.abort(), []);

  function change(model: string) {
    setDraft(model);
    setError("");
  }

  async function save() {
    if (pending.current) return;
    const request = new AbortController();
    pending.current = request;
    setSaving(true);
    setError("");
    try {
      const { model } = await validateInputPredictionModel(endpoint, provider, draft.trim(), request.signal);
      if (!request.signal.aborted) {
        change(model);
        onSave(model);
      }
    } catch (cause) {
      if (!request.signal.aborted) setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      pending.current = null;
      if (!request.signal.aborted) setSaving(false);
    }
  }

  const field = {
    id: "settings-input-prediction-model",
    "aria-describedby": "settings-input-prediction-model-description",
    "aria-invalid": Boolean(error),
    disabled: saving,
  };
  return (
    <>
      <label className="mb-2 block text-sm font-medium" htmlFor={field.id}>{t("provider.model")}</label>
      <div className="flex flex-wrap items-center gap-2">
        {models.length ? (
          <AppSelect
            {...field}
            value={draft}
            onValueChange={change}
            className="min-w-52 flex-1"
            options={[
              { value: "", label: t("settings.inputPredictionModelDefault") },
              ...(draft && !models.some(({ id }) => id === draft) ? [{ value: draft, label: draft }] : []),
              ...models.map(({ id, label }) => ({ value: id, label: label || id })),
            ]}
          />
        ) : (
          <Input
            {...field}
            spellCheck={false}
            autoCorrect="off"
            autoCapitalize="off"
            value={draft}
            onChange={(event) => change(event.currentTarget.value)}
            placeholder={t("settings.inputPredictionModelDefault")}
            className="min-w-52 flex-1"
          />
        )}
        <Button type="button" disabled={!connected || saving || draft.trim() === savedModel} onClick={() => void save()}>
          {t("common.save")}
        </Button>
      </div>
      {error ? <p role="alert" className="mt-2 text-sm text-destructive">{error}</p> : null}
    </>
  );
}
