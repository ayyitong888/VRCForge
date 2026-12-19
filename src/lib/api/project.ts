import { hasTauriInternals, invokeTauriWithAbort, requestJson } from "./http";
import type { ChatSourceRevision } from "./notes-chats";

export type ProjectPrefs = {
  customPaths: string[];
  customProjects: Array<{ path: string; projectType: "general" | "unity" }>;
  hiddenPaths: string[];
};

export type UnityProjectTemplate = {
  name: string;
  path: string;
  unityVersion: string;
  source: "vccBundled" | "vccLocal" | "alcom" | "local";
};

export type UnityProjectCreateRequest = { name: string; parentPath: string; templatePath: string; requestId?: string };

export type ProjectManagerRegistration = {
  catalog: "unityHub" | "vcc" | "alcom";
  status: "registered" | "already_registered" | "manual_required" | "unavailable" | "failed";
  reason?: string;
};

export type UnityProjectCreateResult = {
  ok: boolean;
  projectPath: string;
  catalogs: ProjectManagerRegistration[];
};

export async function fetchProjectCreateOptions(): Promise<UnityProjectTemplate[]> {
  const payload = await invokeTauriWithAbort<{ ok: boolean; templates: UnityProjectTemplate[] }>(
    "fetch_project_create_options", { request: { timeoutMs: 30000 } },
  );
  return payload.templates;
}

export function createUnityProject(request: UnityProjectCreateRequest): Promise<UnityProjectCreateResult> {
  return invokeTauriWithAbort<UnityProjectCreateResult>("create_unity_project", {
    request: { ...request, timeoutMs: 300000 },
  });
}

export function registerUnityProjectManagers(projectPath: string): Promise<UnityProjectCreateResult> {
  return invokeTauriWithAbort<UnityProjectCreateResult>("register_unity_project_managers", {
    request: { projectPath, timeoutMs: 120000 },
  });
}

export type ProjectRecycleResult = {
  ok: boolean;
  path: string;
  deletionMode: "recycle" | "permanent" | "unregistered";
  cleanupWarning?: string;
  sourceRevisions?: ChatSourceRevision[];
};

export async function recycleUnityProject(path: string, confirmation: string, unregisterOnly: boolean): Promise<ProjectRecycleResult> {
  const payload = await invokeTauriWithAbort<ProjectRecycleResult>("recycle_project", {
    request: { path, confirmation, ...(unregisterOnly ? { unregisterOnly } : {}) },
  });
  if (payload.ok !== true || !payload.path) throw new Error("VRCForge did not confirm the project removal.");
  return payload;
}

export type ProjectIndexPathEntry = {
  path: string;
  category?: string;
  size?: number;
  sha256?: string;
};

export type ProjectIndexScanResult = {
  ok: boolean;
  schema: string;
  projectId?: string;
  projectName?: string;
  indexPath?: string;
  error?: string;
  summary?: {
    firstScan?: boolean;
    totalFiles?: number;
    unchangedFiles?: number;
    addedFiles?: number;
    modifiedFiles?: number;
    deletedFiles?: number;
    guidChangeCount?: number;
    hashesComputed?: number;
    hashesReused?: number;
    truncated?: boolean;
    changed?: boolean;
    scannerFamilies?: string[];
  };
  changes?: {
    added?: ProjectIndexPathEntry[];
    modified?: ProjectIndexPathEntry[];
    deleted?: ProjectIndexPathEntry[];
    guidChanges?: Array<{ path?: string; oldGuid?: string; newGuid?: string }>;
  };
  packageFingerprints?: Record<string, unknown>;
  metaGuidCount?: number;
  staleDataPolicy?: string;
  privacy?: Record<string, unknown>;
};

export async function fetchProjectPrefs(endpoint: string): Promise<ProjectPrefs> {
  if (hasTauriInternals()) {
    const payload = await invokeTauriWithAbort<{ ok: boolean; customPaths?: string[]; customProjects?: ProjectPrefs["customProjects"]; hiddenPaths?: string[] }>("fetch_project_prefs", {
      request: { timeoutMs: 30000 },
    });
    return { customPaths: payload.customPaths || [], customProjects: payload.customProjects || [], hiddenPaths: payload.hiddenPaths || [] };
  }
  const payload = await requestJson<{ ok: boolean; customPaths?: string[]; customProjects?: ProjectPrefs["customProjects"]; hiddenPaths?: string[] }>(
    `${endpoint}/api/app/projects/prefs`,
  );
  return { customPaths: payload.customPaths || [], customProjects: payload.customProjects || [], hiddenPaths: payload.hiddenPaths || [] };
}

export async function saveProjectPrefs(endpoint: string, prefs: ProjectPrefs): Promise<ProjectPrefs> {
  if (hasTauriInternals()) {
    const payload = await invokeTauriWithAbort<{ ok: boolean; customPaths?: string[]; customProjects?: ProjectPrefs["customProjects"]; hiddenPaths?: string[] }>("save_project_prefs", {
      request: { customPaths: prefs.customPaths, customProjects: prefs.customProjects, hiddenPaths: prefs.hiddenPaths, timeoutMs: 30000 },
    });
    return { customPaths: payload.customPaths || [], customProjects: payload.customProjects || [], hiddenPaths: payload.hiddenPaths || [] };
  }
  const payload = await requestJson<{ ok: boolean; customPaths?: string[]; customProjects?: ProjectPrefs["customProjects"]; hiddenPaths?: string[] }>(
    `${endpoint}/api/app/projects/prefs`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ customPaths: prefs.customPaths, customProjects: prefs.customProjects, hiddenPaths: prefs.hiddenPaths }),
    },
  );
  return { customPaths: payload.customPaths || [], customProjects: payload.customProjects || [], hiddenPaths: payload.hiddenPaths || [] };
}

export async function scanProjectIndex(
  endpoint: string,
  request: { projectPath: string; maxFiles?: number },
): Promise<ProjectIndexScanResult> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<ProjectIndexScanResult>("scan_project_index", {
      request: { ...request, timeoutMs: 120000 },
    });
  }
  return requestJson<ProjectIndexScanResult>(`${endpoint}/api/app/project-index/scan`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
  });
}
