import { invoke } from "@tauri-apps/api/core";
import { ArrowLeft, Folder, FolderPlus, Loader2, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { UnityProjectCreateRequest, UnityProjectCreateResult, UnityProjectTemplate } from "../../lib/api";
import { registerUnityProjectManagers } from "../../lib/api/project";
import { ApiError } from "../../lib/api/http";
import { Button } from "../ui/button";
import { Input } from "../ui/input";
import { ModalShell } from "../ui/modal-shell";
import { listenPackageProgress, PackageProgressBar, type PackageProgress } from "./package-progress";
import { defaultUnityProjectTemplate, UnityProjectTemplatePicker } from "./unity-project-template-picker";

export type UnityProjectCreation = {
  options: { templates: UnityProjectTemplate[]; loading: boolean; error: string };
  loadOptions: () => void;
  create: (request: UnityProjectCreateRequest) => Promise<UnityProjectCreateResult>;
  select: (path: string) => void;
};

export function UnityProjectCreationModal({ creation, onBack, onClose }: {
  creation: UnityProjectCreation;
  onBack: () => void;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const { templates, loading, error: optionsError } = creation.options;
  const [name, setName] = useState("");
  const [parentPath, setParentPath] = useState("");
  const [templatePath, setTemplatePath] = useState("");
  const [pickingFolder, setPickingFolder] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const [created, setCreated] = useState<UnityProjectCreateResult | null>(null);
  const [progress, setProgress] = useState<PackageProgress | null>(null);
  const activeRequest = useRef<string | null>(null);
  useEffect(() => {
    let disposed = false;
    let stop: (() => void) | undefined;
    void listenPackageProgress((event) => {
      if (!disposed && event.scope === "create" && event.requestId === activeRequest.current) setProgress(event);
    }).then((unlisten) => {
      if (disposed) unlisten();
      else stop = unlisten;
    }).catch(() => undefined);
    return () => {
      disposed = true;
      activeRequest.current = null;
      stop?.();
    };
  }, []);
  const nameRef = useRef<HTMLInputElement>(null);
  const selectedTemplate = templates.find((template) => template.path === templatePath)
    ?? defaultUnityProjectTemplate(templates);
  const destination = parentPath && name.trim() ? `${parentPath.replace(/[\\/]+$/, "")}\\${name.trim()}` : "";

  async function chooseFolder() {
    setPickingFolder(true);
    try {
      const path = await invoke<string | null>("select_folder", { initialPath: parentPath || undefined });
      if (path && path !== parentPath) {
        setParentPath(path);
        setError("");
      }
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setPickingFolder(false);
    }
  }

  function finish(result: UnityProjectCreateResult) {
    if (result.catalogs?.some(row => row.status !== "registered" && row.status !== "already_registered")) {
      setCreated(result);
    } else {
      creation.select(result.projectPath);
    }
  }

  async function retryRegistration(projectPath: string) {
    setSubmitting(true);
    setError("");
    try {
      finish(await registerUnityProjectManagers(projectPath));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setSubmitting(false);
    }
  }

  async function save() {
    if (submitting || pickingFolder || loading || !destination || !selectedTemplate) return;
    const requestId = crypto.randomUUID();
    activeRequest.current = requestId;
    setProgress(null);
    setSubmitting(true);
    setError("");
    try {
      const result = await creation.create({ name: name.trim(), parentPath, templatePath: selectedTemplate.path, requestId });
      if (activeRequest.current === requestId) finish(result);
    } catch (cause) {
      setError(cause instanceof ApiError && cause.code === "project_path_exists"
        ? t("project.creation.pathExists")
        : cause instanceof Error ? cause.message : String(cause));
    } finally {
      activeRequest.current = null;
      setProgress(null);
      setSubmitting(false);
    }
  }

  if (created) {
    const enter = () => creation.select(created.projectPath);
    const names = { unityHub: "Unity Hub", vcc: "VCC", alcom: "ALCOM / VCC" };
    return (
      <ModalShell open labelledBy="registration-title" canDismiss={!submitting} onClose={enter} className="space-y-4 p-6">
        <h2 id="registration-title" className="text-lg font-semibold">{t("project.creation.created")}</h2>
        <p className="break-all text-sm text-muted-foreground">{created.projectPath}</p>
        <ul className="space-y-2 text-sm" aria-live="polite">
          {created.catalogs.map(row => {
            const done = row.status === "registered" || row.status === "already_registered";
            const message = done ? "registered" : row.reason === "manager_running"
              ? row.catalog === "unityHub" ? "exitHub" : "exitCompanions" : "registrationUnconfirmed";
            return <li key={row.catalog} className={done ? "" : "font-medium"}>{names[row.catalog]} · {t(`project.creation.${message}`)}</li>;
          })}
        </ul>
        {error && <p role="alert" className="break-words text-sm text-destructive">{error}</p>}
        <div className="flex flex-wrap justify-end gap-2">
          <Button variant="outline" disabled={submitting} onClick={() => void retryRegistration(created.projectPath)}>
            {submitting && <Loader2 className="h-4 w-4 animate-spin" />}{t("project.creation.retryRegistration")}
          </Button>
          <Button disabled={submitting} onClick={enter}>{t("project.creation.enterProject")}</Button>
        </div>
      </ModalShell>
    );
  }

  return (
    <ModalShell open labelledBy="unity-project-create-title" initialFocusRef={nameRef}
      canDismiss={!submitting && !pickingFolder} onClose={onBack} className="flex max-h-[80vh] flex-col overflow-hidden p-6">
        <div className="flex min-w-0 items-center gap-2">
          <Button type="button" variant="ghost" size="icon-sm" className="shrink-0 p-0" aria-label={t("project.creation.back")} disabled={submitting || pickingFolder} onClick={onBack}>
            <ArrowLeft className="h-4 w-4" />
          </Button>
          <FolderPlus className="h-5 w-5 shrink-0 text-primary" />
          <h2 id="unity-project-create-title" className="min-w-0 flex-1 truncate text-lg font-semibold">
            {t("project.creation.open")}
          </h2>
          <Button type="button" variant="ghost" size="icon-sm" className="shrink-0 p-0" aria-label={t("common.close")} disabled={submitting || pickingFolder} onClick={onClose}>
            <X className="h-4 w-4" />
          </Button>
        </div>
        <div className="app-scrollbar -ml-1 mt-4 min-h-0 flex-1 overflow-y-auto px-1">
          <form className="space-y-4" onSubmit={(event) => { event.preventDefault(); void save(); }}>
            {selectedTemplate ? (
              <UnityProjectTemplatePicker
                templates={templates}
                selected={selectedTemplate}
                disabled={submitting || loading}
                onSelect={setTemplatePath}
              />
            ) : (
              <div className="space-y-1.5">
                <p className="text-sm font-medium">{t("project.creation.template")}</p>
                <p className="text-sm text-muted-foreground">
                  {t(loading ? "common.loading" : "project.creation.noTemplates")}
                </p>
              </div>
            )}
            {optionsError && (
              <div className="flex flex-wrap items-center gap-2">
                <p role="alert" className="min-w-0 flex-1 break-words text-sm text-destructive">{optionsError}</p>
                <Button type="button" variant="outline" size="sm" className="px-2" onClick={creation.loadOptions}>
                  {t("startupSplash.retry")}
                </Button>
              </div>
            )}
            <label className="block space-y-1.5 text-sm font-medium">
              <span>{t("project.creation.name")}</span>
              <Input spellCheck={false} autoCorrect="off" autoCapitalize="off" ref={nameRef} size="sm" className="w-full" value={name} disabled={submitting} onChange={(event) => {
                const nextName = event.target.value;
                if (nextName.trim() !== name.trim()) setError("");
                setName(nextName);
              }} required />
            </label>
            <div className="space-y-1.5">
              <p className="text-sm font-medium">{t("project.creation.parentFolder")}</p>
              <Button type="button" variant="outline" className="w-full justify-start" disabled={submitting || pickingFolder} onClick={() => void chooseFolder()}>
                {pickingFolder ? <Loader2 className="h-4 w-4 shrink-0 animate-spin" /> : <Folder className="h-4 w-4 shrink-0" />}
                {parentPath && <span className="min-w-0 flex-1 truncate text-left text-muted-foreground" data-app-tooltip={parentPath}>{parentPath}</span>}
                <span className="shrink-0">{t("project.creation.chooseFolder")}</span>
              </Button>
              {destination && <p className="select-text break-all text-xs text-muted-foreground">{t("project.creation.destination", { path: destination })}</p>}
            </div>
            {progress && <PackageProgressBar progress={progress} />}
            {error && <p role="alert" className="break-words text-sm text-destructive">{error}</p>}
            <div className="flex justify-end">
              <Button type="submit" disabled={submitting || pickingFolder || loading || !destination || !selectedTemplate}>
                {submitting && <Loader2 className="h-4 w-4 animate-spin" />}
                {t(submitting ? "project.creation.creating" : "project.creation.submit")}
              </Button>
            </div>
          </form>
        </div>
    </ModalShell>
  );
}
