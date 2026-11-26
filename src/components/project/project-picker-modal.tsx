import { Edit3, Eye, EyeOff, Folder, FolderPlus, Loader2, RefreshCw, Trash2, X } from "lucide-react";
import { useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { ProjectSnapshot } from "../../lib/api";
import type { ProjectType } from "../../lib/chat-types";
import { normalizeProjectPathKey, projectKey, shortPath } from "../../lib/project-path";
import { Button } from "../ui/button";
import { HoverScrollText } from "../ui/hover-scroll-text";
import { UnityProjectCreationModal, type UnityProjectCreation } from "./unity-project-creation-modal";

type ProjectEntry = NonNullable<ProjectSnapshot["projects"]>[number];

export function ProjectPickerModal({
  open,
  projects,
  hiddenProjects,
  customPathSet,
  saving,
  newProjectPath,
  error,
  onClose,
  onSelectProject,
  onRemoveCustomProject,
  onRestoreProject,
  onNewProjectPathChange,
  onBrowseProjectFolder,
  pickingProjectFolder = false,
  onClearError,
  onAddProjectPath,
  onRefreshProjects,
  loadingProjects = false,
  discoveryPending = false,
  projectListError = "",
  editingProjectPath = "",
  editProjectPathDraft = "",
  onEditProjectPathChange,
  onStartEditProject,
  onCancelEditProject,
  onSaveEditProject,
  projectType = "general",
  onProjectTypeChange,
  creation,
}: {
  open: boolean;
  projects: ProjectEntry[];
  hiddenProjects: ProjectEntry[];
  customPathSet: Set<string>;
  saving: boolean;
  newProjectPath: string;
  error: string;
  onClose: () => void;
  onSelectProject: (projectKey: string) => void;
  onRemoveCustomProject: (path: string) => void;
  onRestoreProject: (path: string) => void;
  onNewProjectPathChange: (value: string) => void;
  onBrowseProjectFolder?: () => void;
  pickingProjectFolder?: boolean;
  onClearError: () => void;
  onAddProjectPath: () => void;
  onRefreshProjects?: () => void;
  loadingProjects?: boolean;
  discoveryPending?: boolean;
  projectListError?: string;
  editingProjectPath?: string;
  editProjectPathDraft?: string;
  onEditProjectPathChange?: (value: string) => void;
  onStartEditProject?: (path: string) => void;
  onCancelEditProject?: () => void;
  onSaveEditProject?: () => void;
  projectType?: ProjectType;
  onProjectTypeChange?: (value: ProjectType) => void;
  creation?: UnityProjectCreation;
}) {
  const { t } = useTranslation();
  const [showCreation, setShowCreation] = useState(false);
  const pickerRef = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const picker = pickerRef.current;
    if (!open || !picker) return;
    const opener = document.activeElement;
    picker.showModal();
    return () => {
      picker.close();
      if (document.activeElement === document.body && opener instanceof HTMLElement) opener.focus();
    };
  }, [open]);
  if (!open) {
    return null;
  }
  function closeCreation() {
    setShowCreation(false);
    onClose();
  }
  const creating = showCreation && Boolean(creation);
  return (
    <>
    <dialog ref={pickerRef} aria-labelledby="project-picker-title" aria-hidden={creating || undefined}
      onCancel={(event) => { event.preventDefault(); onClose(); }}
      className={`m-auto w-[min(32rem,calc(100vw-3rem))] overflow-visible bg-transparent text-foreground ${creating ? "backdrop:bg-transparent" : "backdrop:bg-black/35"}`}>
      <section className={`flex max-h-[80vh] w-full flex-col rounded-lg border border-border bg-card p-6 shadow-panel ${creating ? "opacity-0" : ""}`}>
        <div className="flex min-w-0 items-center gap-2">
          <FolderPlus className="h-5 w-5 shrink-0 text-primary" />
          <h2 id="project-picker-title" className="truncate text-lg font-semibold">{t("project.selectProjectTitle")}</h2>
          <button
            type="button"
            className="ml-auto shrink-0 rounded p-1 text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
            aria-label={t("common.close")}
            onClick={onClose}
          >
            <X className="h-4 w-4" />
          </button>
        </div>
        <div className="app-scrollbar mt-4 min-h-0 flex-1 space-y-5 overflow-y-auto pr-1">
          <div>
            <div className="mb-2 text-xs font-medium text-muted-foreground">{t("project.addProjectFolder")}</div>
            <div className="mb-2 flex gap-3" role="radiogroup" aria-label={t("project.chooseProjectType")}>
              {(["general", "unity"] as const).map((value) => (
                <label key={value} className="flex items-center gap-1.5 text-xs">
                  <input
                    type="radio"
                    className="accent-primary"
                    name="project-type"
                    value={value}
                    checked={projectType === value}
                    disabled={saving || pickingProjectFolder}
                    onChange={() => onProjectTypeChange?.(value)}
                  />
                  {t(value === "general" ? "project.generalProject" : "project.unityProject")}
                </label>
              ))}
            </div>
            {onBrowseProjectFolder ? (
              <div className="flex flex-wrap items-center gap-2">
                <Button type="button" variant="outline" disabled={saving || pickingProjectFolder} onClick={onBrowseProjectFolder}>
                  {saving || pickingProjectFolder ? <Loader2 className="h-4 w-4 animate-spin" /> : <Folder className="h-4 w-4" />}
                  {t("project.chooseProjectFolder")}
                </Button>
                {projectType === "unity" && creation && (
                  <Button type="button" variant="outline" disabled={saving || pickingProjectFolder} onClick={() => {
                    setShowCreation(true);
                    creation.loadOptions();
                  }}>
                    <FolderPlus className="h-4 w-4" />
                    {t("project.creation.open")}
                  </Button>
                )}
              </div>
            ) : <div className="flex gap-2">
              <input
                spellCheck={false}
                autoCorrect="off"
                autoCapitalize="off"
                value={newProjectPath}
                onChange={(event) => {
                  onNewProjectPathChange(event.target.value);
                  onClearError();
                }}
                onKeyDown={(event) => {
                  if (event.key === "Enter" && !event.nativeEvent.isComposing) {
                    event.preventDefault();
                    onAddProjectPath();
                  }
                }}
                placeholder={t(projectType === "general" ? "project.generalPathPlaceholder" : "project.pathPlaceholder")}
                className="h-9 min-w-0 flex-1 rounded-md border border-border bg-background px-3 text-sm outline-none focus:border-primary"
              />
              <Button type="button" disabled={saving || !newProjectPath.trim()} onClick={onAddProjectPath}>
                {saving ? <Loader2 className="h-4 w-4 animate-spin" /> : null}
                {t("common.add")}
              </Button>
            </div>}
            {error ? <p className="mt-2 text-xs text-destructive">{error}</p> : null}
            {!onBrowseProjectFolder && <p className="mt-2 text-xs text-muted-foreground">{t(projectType === "general" ? "project.generalPathHint" : "project.pathHint")}</p>}
          </div>
          <div>
            <div className="mb-2 flex items-center gap-2 text-xs font-medium text-muted-foreground">
              <span className="flex-1">{t("project.scannedProjects")}</span>
              <Button type="button" variant="ghost" className="h-7 px-2 text-xs" disabled={loadingProjects} onClick={onRefreshProjects}>
                {loadingProjects ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="mr-1 h-3.5 w-3.5" />}
                {t("project.refreshProjects")}
              </Button>
            </div>
            {projectListError ? <p className="mb-2 rounded-md border border-destructive/40 px-3 py-2 text-xs text-destructive">{projectListError}</p> : null}
            {projects.length > 0 ? (
              <div className="space-y-1">
                {projects.map((project) => {
                  const key = projectKey(project);
                  return (
                    <div key={key}>
                    <div className="group flex min-w-0 items-center gap-2 rounded-md px-2 py-1.5 transition-colors hover:bg-muted">
                      <button
                        type="button"
                        className="flex min-w-0 flex-1 items-center gap-2 text-left text-sm"
                        onClick={() => onSelectProject(key)}
                      >
                        <Folder className="h-4 w-4 shrink-0 text-muted-foreground" />
                        <HoverScrollText text={project.name || shortPath(project.path || "")} />
                        <span className="min-w-0 truncate text-xs text-muted-foreground">{project.path}</span>
                      </button>
                      {(
                        <>
                        <button
                          type="button"
                          data-app-tooltip={t("project.removeFromList")}
                          aria-label={t("project.removeFromList")}
                          disabled={saving}
                          className="shrink-0 rounded p-1 text-muted-foreground opacity-0 transition-colors hover:bg-background hover:text-destructive group-hover:opacity-100"
                          onClick={() => onRemoveCustomProject(project.path || "")}
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                        <button
                          type="button"
                          data-app-tooltip={t("project.editPath")}
                          aria-label={t("project.editPath")}
                          disabled={saving}
                          className="shrink-0 rounded p-1 text-muted-foreground opacity-0 transition-colors hover:bg-background hover:text-foreground group-hover:opacity-100"
                          onClick={() => onStartEditProject?.(project.path || "")}
                        >
                          <Edit3 className="h-3.5 w-3.5" />
                        </button>
                        </>
                      )}
                    </div>
                    {editingProjectPath === (project.path || "") ? (
                      <div className="ml-8 flex gap-2 px-2 pb-2">
                        <input spellCheck={false} autoCorrect="off" autoCapitalize="off" value={editProjectPathDraft} onChange={(event) => onEditProjectPathChange?.(event.target.value)} className="h-8 min-w-0 flex-1 rounded-md border border-border bg-background px-2 text-xs" aria-label={t("project.editPath")} />
                        <Button type="button" className="h-8 px-2 text-xs" disabled={saving || !editProjectPathDraft.trim()} onClick={onSaveEditProject}>{t("common.save")}</Button>
                        <Button type="button" variant="ghost" className="h-8 px-2 text-xs" disabled={saving} onClick={onCancelEditProject}>{t("common.cancel")}</Button>
                      </div>
                    ) : null}
                    </div>
                  );
                })}
              </div>
            ) : (
              <p className="rounded-md border border-dashed border-border px-3 py-2 text-xs text-muted-foreground">{loadingProjects ? t("project.scanningProjects") : projectListError ? t("project.projectListUnavailable") : discoveryPending ? t("project.scanNotStarted") : t("project.noProjectsHint")}</p>
            )}
          </div>
          {hiddenProjects.length > 0 ? (
            <div>
              <div className="mb-2 text-xs font-medium text-muted-foreground">{t("project.hiddenProjects")}</div>
              <div className="space-y-1">
                {hiddenProjects.map((project) => (
                  <div key={project.path} className="flex min-w-0 items-center gap-2 rounded-md px-2 py-1.5 text-sm text-muted-foreground">
                    <EyeOff className="h-4 w-4 shrink-0" />
                    <HoverScrollText className="flex-1" text={project.name || shortPath(project.path || "")} />
                    <Button type="button" variant="outline" className="h-7 shrink-0 px-2 text-xs" disabled={saving} onClick={() => onRestoreProject(project.path || "")}>
                      <Eye className="mr-1 h-3.5 w-3.5" />
                      {t("project.restore")}
                    </Button>
                  </div>
                ))}
              </div>
            </div>
          ) : null}
        </div>
      </section>
    </dialog>
    {showCreation && creation ? <UnityProjectCreationModal
      creation={{ ...creation, select: (path) => { creation.select(path); closeCreation(); } }}
      onBack={() => setShowCreation(false)}
      onClose={closeCreation}
    /> : null}
    </>
  );
}
