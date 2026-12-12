import type { ProjectType } from "../../lib/chat-types";
import { normalizeProjectPathKey, projectKey } from "../../lib/project-path";

type SavedProject = { path: string; projectType: ProjectType };
type ProjectNavigation = {
  activeProjectPath: string;
  projectItems: readonly { path?: string; name?: string; projectType?: ProjectType }[];
  activateWorkspace: () => void;
  selectProject: (path: string, type: ProjectType) => void;
  newConversation: (path: string | undefined, type: ProjectType) => void;
  clearDraftHandoff: () => void;
  addProjectPath: () => Promise<SavedProject | undefined>;
  browseProjectFolder: () => Promise<SavedProject | undefined>;
  saveEditProject: () => Promise<SavedProject | undefined>;
  hideProjectPath: (path: string) => Promise<boolean | undefined>;
  removeCustomProjectPath: (path: string) => Promise<boolean>;
};

export function projectNavigation({
  activeProjectPath, projectItems, activateWorkspace, selectProject, newConversation,
  clearDraftHandoff, addProjectPath, browseProjectFolder, saveEditProject, hideProjectPath, removeCustomProjectPath,
}: ProjectNavigation) {
  const projectTypeForPath = (projectPath: string): ProjectType => {
    const normalized = normalizeProjectPathKey(projectPath);
    const project = projectItems.find((candidate) => normalizeProjectPathKey(projectKey(candidate)) === normalized);
    return project?.projectType === "general" ? "general" : "unity";
  };
  const selectProjectByPath = (projectPath: string) => {
    activateWorkspace();
    selectProject(projectPath, projectTypeForPath(projectPath));
  };
  const newConversationForProject = (projectPath?: string) => {
    activateWorkspace();
    clearDraftHandoff();
    newConversation(projectPath, projectPath ? projectTypeForPath(projectPath) : "general");
  };

  async function openSavedProject(operation: () => Promise<SavedProject | undefined>) {
    const saved = await operation();
    if (!saved) return;
    activateWorkspace();
    selectProject(saved.path, saved.projectType);
  }

  async function leaveHiddenProject(path: string, operation: (path: string) => Promise<boolean | undefined>) {
    if (await operation(path) && normalizeProjectPathKey(activeProjectPath) === normalizeProjectPathKey(path)) {
      newConversationForProject("");
    }
  }

  return {
    selectProjectByPath, newConversationForProject,
    addProject: () => void openSavedProject(addProjectPath),
    browseProject: () => void openSavedProject(browseProjectFolder),
    saveProjectEdit: () => void openSavedProject(saveEditProject),
    hideProject: (path: string) => void leaveHiddenProject(path, hideProjectPath),
    removeCustomProject: (path: string) => void leaveHiddenProject(path, removeCustomProjectPath),
  };
}
