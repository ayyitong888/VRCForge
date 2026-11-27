import { useEffect, useMemo, useState } from "react";
import type { AppHealth } from "../lib/api";
import { normalizeProjectPathKey } from "../lib/project-path";

export function useDoctorStartupPrompt(endpoint: string, runtimeConnected: boolean, health?: AppHealth) {
  const project = normalizeProjectPathKey(health?.state?.selectedProjectPath || health?.projects?.selectedProjectPath);
  const scope = JSON.stringify([endpoint, project]);
  const latest = useMemo(() => {
    const errors: string[] = [];
    let warnings = 0;
    for (const [id, item] of Object.entries(health?.components || {})) {
      if (item.status === "error") errors.push(JSON.stringify([id, item.message]));
      if (item.status === "warning") warnings += 1;
    }
    return { errors, warnings };
  }, [health?.components]);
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
