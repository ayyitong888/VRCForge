import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Button } from "../../components/ui/button";
import { InlineAlert } from "../../components/ui/inline-alert";
import { Input } from "../../components/ui/input";
import { formatVertexProjectLocation, parseVertexProjectLocation } from "../../lib/vertex-account";

type Props = {
  onboarding?: boolean;
  configured: boolean;
  saving: boolean;
  onImport: (file: File) => Promise<void>;
  onClear: () => Promise<void>;
};

export function VertexAccountSettings({ onboarding, configured, saving, onImport, onClear }: Props) {
  const { t } = useTranslation();
  const input = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  const [error, setError] = useState("");
  async function importFile() {
    if (!file) return;
    setError("");
    try {
      await onImport(file);
      setFile(null);
      if (input.current) input.current.value = "";
    } catch {
      setError(t("provider.vertexAccountImportFailed"));
    }
  }
  async function clear() {
    setError("");
    try { await onClear(); } catch { setError(t("provider.vertexAccountClearFailed")); }
  }
  return (
    <section data-onboarding-provider={onboarding ? "credentials" : undefined} className="grid gap-2 rounded-lg border border-border p-3" aria-label={t("provider.vertexAccountTitle")}>
      <div className="text-sm font-medium">{t("provider.vertexAccountTitle")}</div>
      <p className="text-xs text-muted-foreground">{t("provider.vertexAccountDescription")}</p>
      <div className="text-xs text-muted-foreground" role="status">
        {configured ? t("provider.vertexAccountConfigured") : t("provider.vertexAccountAdc")}
      </div>
      <Input ref={input} type="file" accept=".json,application/json" disabled={saving}
        aria-label={t("provider.vertexAccountFile")} onChange={(event) => setFile(event.currentTarget.files?.[0] ?? null)} />
      <div className="flex flex-wrap justify-end gap-2">
        <Button type="button" variant="outline" disabled={saving || !file} onClick={() => void importFile()}>
          {t("provider.vertexAccountImport")}
        </Button>
        {configured ? <Button type="button" variant="outline" disabled={saving} onClick={() => void clear()}>
          {t("provider.vertexAccountClear")}
        </Button> : null}
      </div>
      <p className="text-xs text-muted-foreground">{t("provider.vertexAccountShared")}</p>
      {error ? <InlineAlert tone="error">{error}</InlineAlert> : null}
    </section>
  );
}

export function VertexProjectLocationSettings({ onboarding, value, disabled, onChange }: { onboarding?: boolean; value: string; disabled?: boolean; onChange: (value: string) => void }) {
  const { t } = useTranslation();
  const { projectId, region } = parseVertexProjectLocation(value);
  return <>
    <label data-onboarding-provider={onboarding ? "endpoint" : undefined} className="grid min-w-0 gap-2 text-sm">
      <span className="font-medium text-muted-foreground">{t("provider.vertexProjectId")}</span>
      <Input value={projectId} disabled={disabled} onChange={(event) => onChange(formatVertexProjectLocation(event.target.value, region))} className="w-full" />
    </label>
    <label className="grid min-w-0 gap-2 text-sm">
      <span className="font-medium text-muted-foreground">{t("provider.vertexRegion")}</span>
      <Input value={region} disabled={disabled} onChange={(event) => onChange(formatVertexProjectLocation(projectId, event.target.value))} className="w-full" />
    </label>
  </>;
}
