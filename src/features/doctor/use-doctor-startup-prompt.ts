import { useEffect, useMemo, useState } from "react";
import type { AppHealth } from "../../lib/api";
import { normalizeProjectPathKey } from "../../lib/project-path";

const UNITY_HEALTH_COMPONENTS = new Set([
  "selectedUnityProject", "unityPluginInstalled", "mcpPackageConfigured",
  "unityMcpBridgeReachable", "unityMcpInstance", "vrcForgeUnityTools",
]);

export function useDoctorStartupPrompt(
  endpoint: string, runtimeConnected: boolean, health?: AppHealth,
  workspaceProjectPath?: string, workspaceUnityComponents?: AppHealth["components"],
) {
  const globalProject = normalizeProjectPathKey(health?.state?.selectedProjectPath || health?.projects?.selectedProjectPath);
  const project = workspaceProjectPath === undefined ? globalProject : normalizeProjectPathKey(workspaceProjectPath);
  const useGlobalUnityComponents = workspaceProjectPath === undefined || (Boolean(project) && project === globalProject);
  const scope = JSON.stringify([endpoint, project]);
  const latest = useMemo(() => {
    const errors: string[] = [];
    let warnings = 0;
    const components = Object.fromEntries(Object.entries(health?.components || {}).filter(
      ([id]) => useGlobalUnityComponents || !UNITY_HEALTH_COMPONENTS.has(id),
    ));
    Object.assign(components, workspaceUnityComponents);
    for (const [id, item] of Object.entries(components)) {
      if (item.status === "error") errors.push(JSON.stringify([id, item.message]));
      if (item.status === "warning") warnings += 1;
    }
    return { errors, warnings };
  }, [health?.components, useGlobalUnityComponents, workspaceUnityComponents]);
  const [complete, setComplete] = useState<{ scope: string; findings: typeof latest } | null>(null);
  const [ignored, setIgnored] = useState<{ scope: string; errors: string[] } | null>(null);
  const hasHealth = Boolean(health);
  const deferred = health?.deferredDiagnostics === true;

  useEffect(() => {
    if (!runtimeConnected || !hasHealth) {
      setComplete(null);
    } else if (deferred) {
      setComplete((current) => current?.scope === scope ? current : null);
    } else {
      setComplete({ scope, findings: latest });
    }
  }, [runtimeConnected, hasHealth, deferred, scope, latest]);

  // Lightweight bootstrap keeps live status fresh but cannot clear verified diagnostics.
  const { errors, warnings } = deferred && complete?.scope === scope ? complete.findings : latest;

  useEffect(() => {
    setIgnored((current) => {
      if (!current || !runtimeConnected || current.scope !== scope) return null;
      const remaining = current.errors.filter((entry) => errors.includes(entry));
      return remaining.length === current.errors.length ? current : { scope, errors: remaining };
    });
  }, [errors, runtimeConnected, scope]);

  return {
    healthErrors: errors.length,
    healthWarnings: warnings,
    showDoctorPrompt: runtimeConnected && errors.some((entry) => ignored?.scope !== scope || !ignored.errors.includes(entry)),
    dismissDoctorPrompt: () => setIgnored({ scope, errors }),
  };
}
