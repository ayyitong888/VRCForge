import { Loader2, RefreshCw } from "lucide-react";
import { invoke } from "@tauri-apps/api/core";
import { useCallback, useEffect, useState } from "react";
import type { FormEvent } from "react";
import { useTranslation } from "react-i18next";
import {
  fetchDataRoot,
  updateDataRoot,
  type DataRootInfo,
  type DataRootUpdateResult,
} from "../../lib/api";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";
import { Input } from "../ui/input";
import { Checkbox } from "../ui/checkbox";
import { hasTauriInternals } from "../../lib/api/http";

/**
 * Pure classification of the POST /api/app/settings/data-root response so the
 * failure branch stays testable without a renderer. `ok: false` always carries
 * at least one user-facing error; the fallback covers an empty error list.
 */
export function dataRootUpdateOutcome(
  result: DataRootUpdateResult,
  fallbackError: string,
): { ok: boolean; errors: string[]; migrated: string[] } {
  if (result.ok === true) {
    return { ok: true, errors: [], migrated: Array.isArray(result.migrated) ? result.migrated : [] };
  }
  const errors = Array.isArray(result.errors) && result.errors.length > 0 ? result.errors : [fallbackError];
  return { ok: false, errors, migrated: [] };
}

type DataRootSettingsPanelProps = {
  endpoint: string;
};

function formatDataRootSize(bytes: number, locale: string) {
  const units = ["B", "KB", "MB", "GB", "TB"];
  const order = bytes > 0 ? Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1) : 0;
  return new Intl.NumberFormat(locale, { maximumFractionDigits: 1 }).format(bytes / 1024 ** order) + " " + units[order];
}

export function DataRootSettingsPanel({ endpoint }: DataRootSettingsPanelProps) {
  const { t, i18n } = useTranslation();
  const [dataRoot, setDataRoot] = useState<DataRootInfo | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [draftPath, setDraftPath] = useState("");
  const [saving, setSaving] = useState(false);
  const [saveSuccess, setSaveSuccess] = useState(false);
  const [saveErrors, setSaveErrors] = useState<string[]>([]);
  const [mergeReviewed, setMergeReviewed] = useState(false);
  const [reviewedOldRoot, setReviewedOldRoot] = useState("");

  const loadDataRoot = useCallback(async () => {
    setLoading(true);
    setLoadError("");
    try {
      const info = await fetchDataRoot(endpoint);
      setDataRoot(info);
      setDraftPath(info.pendingPath || info.path);
      setSaveSuccess(false);
      setSaveErrors([]);
      setMergeReviewed(false);
      setReviewedOldRoot("");
    } catch (cause) {
      setLoadError(cause instanceof Error && cause.message ? cause.message : t("settings.dataRootLoadFailed"));
    } finally {
      setLoading(false);
    }
  }, [endpoint, t]);

  useEffect(() => {
    void loadDataRoot();
  }, [loadDataRoot]);

  async function saveDataRoot(nextPath: string, adoptExisting = false) {
    if (!nextPath || saving) {
      return;
    }
    setSaving(true);
    setSaveSuccess(false);
    setSaveErrors([]);
    try {
      const result = await updateDataRoot(endpoint, nextPath, adoptExisting);
      const outcome = dataRootUpdateOutcome(result, t("settings.dataRootSaveFailed"));
      if (!outcome.ok) {
        setSaveErrors(outcome.errors);
        return;
      }
      setSaveSuccess(true);
      setMergeReviewed(false);
      setReviewedOldRoot("");
      if (result.dataRoot) {
        setDataRoot(result.dataRoot);
        setDraftPath(result.dataRoot.pendingPath || result.dataRoot.path);
      }
    } catch (cause) {
      setSaveErrors([cause instanceof Error && cause.message ? cause.message : t("settings.dataRootSaveFailed")]);
    } finally {
      setSaving(false);
    }
  }

  function submitDataRoot(event: FormEvent) {
    event.preventDefault();
    void saveDataRoot(draftPath.trim());
  }

  async function openRoot(path: string) {
    try {
      await invoke("open_local_folder", { path });
    } catch (cause) {
      setSaveErrors([cause instanceof Error ? cause.message : String(cause)]);
    }
  }

  const split = dataRoot?.split;
  const managed = dataRoot?.environmentManaged;
  const retainedRoots = dataRoot?.retainedRoots ?? [];
  return (
    <div data-vrcforge-data-root className="rounded-xl border border-border bg-card p-4">
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <h3 className="text-sm font-semibold">{t("settings.dataRootTitle")}</h3>
        {dataRoot ? (
          <Badge tone={dataRoot.writable ? "ok" : "warn"} className="shrink-0">
            {dataRoot.writable ? t("settings.dataRootWritable") : t("settings.dataRootNotWritable")}
          </Badge>
        ) : null}
        {loading ? <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" /> : null}
      </div>
      <p className="mt-1 text-xs text-muted-foreground">{t("settings.dataRootDesc")}</p>
      {loadError ? <p className="mt-2 text-xs text-destructive">{loadError}</p> : null}
      {dataRoot ? (
        <p data-vrcforge-data-root-path className="mt-2 truncate text-xs text-muted-foreground/70">
          {dataRoot.path}
        </p>
      ) : null}
      {dataRoot?.inProgramFiles ? (
        <p data-vrcforge-data-root-program-files className="mt-2 text-xs text-destructive">
          {t("settings.dataRootProgramFilesWarning")}
        </p>
      ) : null}
      {managed ? <p role="status" className="mt-2 text-xs text-muted-foreground">{t("settings.dataRootEnvironmentManaged")}</p> : null}
      {split ? (
        <div data-vrcforge-data-root-split className="mt-3 rounded-lg border border-warning p-3 text-sm">
          <p role="status" className="font-medium text-warning">{t("settings.dataRootSplitTitle")}</p>
          <p className="mt-1 text-xs text-muted-foreground">{t("settings.dataRootSplitGuide")}</p>
          <dl className="mt-2 grid gap-2">
            {[
              { label: t("settings.dataRootActivePath"), path: split.currentPath, items: split.currentItems },
              { label: t("settings.dataRootMigratedPath"), path: split.targetPath, items: split.targetItems },
            ].map(({ label, path, items }) => (
              <div key={path}>
                <dt className="text-xs font-medium">{label}</dt>
                <dd className="break-all text-xs">{path}</dd>
                {items.length ? <dd className="text-xs text-muted-foreground">{items.join(", ")}</dd> : null}
                {hasTauriInternals() && items.length ? (
                  <Button variant="outline" type="button" size="sm" className="mt-1" onClick={() => void openRoot(path)}>
                    {t("settings.dataRootOpenFolder", { label })}
                  </Button>
                ) : null}
              </div>
            ))}
          </dl>
          {split.conflicts.length ? (
            <p className="mt-2 text-xs text-warning">{t("settings.dataRootSplitConflicts", { entries: split.conflicts.join(", ") })}</p>
          ) : null}
          {!managed && split.targetItems.length ? (
            <div className="mt-2 flex flex-wrap items-center gap-2">
              <label className="flex items-center gap-2 text-xs">
                <Checkbox checked={mergeReviewed} onCheckedChange={(checked) => setMergeReviewed(checked === true)} />
                {t("settings.dataRootMergeReviewed")}
              </label>
              <Button type="button" size="sm" disabled={saving || !mergeReviewed}
                onClick={() => void saveDataRoot(split.targetPath, true)}>
                {t("settings.dataRootUseMerged")}
              </Button>
            </div>
          ) : null}
        </div>
      ) : null}
      <form onSubmit={submitDataRoot} className="mt-3">
        <Input
          spellCheck={false}
          autoCorrect="off"
          autoCapitalize="off"
          data-vrcforge-data-root-input
          value={draftPath}
          onChange={(event) => setDraftPath(event.target.value)}
          disabled={saving || loading || Boolean(managed) || Boolean(split)}
          placeholder={t("settings.dataRootPlaceholder")}
          className="w-full py-2 disabled:bg-muted"
        />
        <div className="mt-3 flex items-center justify-end gap-2">
          <Button type="button" variant="outline" disabled={saving || loading} onClick={() => void loadDataRoot()}>
            <RefreshCw className="h-4 w-4" />
            {t("settings.dataRootReload")}
          </Button>
          <Button data-vrcforge-data-root-save type="submit" disabled={saving || loading || Boolean(managed) || Boolean(split) || !draftPath.trim()}>
            {saving ? <Loader2 className="h-4 w-4 animate-spin" /> : null}
            {t("common.save")}
          </Button>
        </div>
      </form>
      {saveErrors.length ? (
        <ul data-vrcforge-data-root-errors className="mt-3 space-y-1 text-xs text-destructive">
          {saveErrors.map((error) => (
            <li key={error}>{error}</li>
          ))}
        </ul>
      ) : null}
      {dataRoot?.startupError ? (
        <div className="mt-2 flex flex-wrap items-center gap-2">
          <p role="status" className="text-xs text-destructive">{t("settings.dataRootStartupFailed", { error: dataRoot.startupError })}</p>
          {!managed ? (
            <Button type="button" variant="outline" size="sm" disabled={saving}
              onClick={() => void saveDataRoot(dataRoot.path)}>{t("common.cancel")}</Button>
          ) : null}
        </div>
      ) : null}
      {saveSuccess || (dataRoot?.pendingPath && !dataRoot.startupError) ? (
        <div data-vrcforge-data-root-success className="mt-3 text-xs">
          {saveSuccess ? <p className="font-medium text-foreground">{t("settings.dataRootSaveSuccess")}</p> : null}
          {dataRoot?.pendingPath ? (
            <>
              <p className="mt-1 break-all">{t("settings.dataRootPendingPath", { path: dataRoot.pendingPath })}</p>
              <p className="mt-1 font-medium text-foreground">{t("settings.dataRootRestartRequired")}</p>
            </>
          ) : null}
        </div>
      ) : null}
      {retainedRoots.length ? (
        <div data-vrcforge-data-root-retained className="mt-3 rounded-lg border border-border p-3 text-xs">
          <p role="status" className="font-medium">{t("settings.dataRootRetainedTitle")}</p>
          <p className="mt-1 text-muted-foreground">{t("settings.dataRootRetainedGuide")}</p>
          <ul className="mt-2 space-y-2">
            {retainedRoots.map((root) => {
              const size = formatDataRootSize(root.bytes, i18n.language);
              return (
                <li key={root.path} className="break-all rounded border border-border p-2">
                  <p>{root.path}</p>
                  <p className="text-muted-foreground">
                    {t(root.sizeComplete ? "settings.dataRootRetainedSize" : "settings.dataRootRetainedPartialSize", { size })}
                  </p>
                  {root.containsLiveData ? (
                    <p className="mt-1 text-warning">{t("settings.dataRootRetainedLiveData")}</p>
                  ) : null}
                  {hasTauriInternals() ? (
                    <div className="mt-2 flex flex-wrap items-center gap-2">
                      <label className="flex items-center gap-2">
                        <Checkbox checked={reviewedOldRoot === root.path}
                          onCheckedChange={(checked) => setReviewedOldRoot(checked === true ? root.path : "")} />
                        {t("settings.dataRootRetainedReviewed")}
                      </label>
                      <Button type="button" variant="outline" size="sm" disabled={reviewedOldRoot !== root.path}
                        onClick={() => {
                          setReviewedOldRoot("");
                          void openRoot(root.path);
                        }}>
                        {t("settings.dataRootRetainedOpen")}
                      </Button>
                    </div>
                  ) : null}
                </li>
              );
            })}
          </ul>
        </div>
      ) : null}
    </div>
  );
}
