import { useCallback, useEffect, useState } from "react";

import { fetchScopedUnityReadiness, type ScopedUnityReadiness } from "../lib/api";
import { normalizeProjectPathKey } from "../lib/project-path";

const POLL_DELAY_MS = 5000;
const EMPTY_COMPONENTS: ScopedUnityReadiness["components"] = {};

type ProjectReadiness = {
  scope: string;
  loading: boolean;
  components: ScopedUnityReadiness["components"];
  error: string;
};

export function useScopedUnityReadiness(endpoint: string, projectPath: string, enabled: boolean) {
  const projectKey = normalizeProjectPathKey(projectPath);
  const scope = `${endpoint}\n${projectKey}`;
  const [state, setState] = useState<ProjectReadiness>();
  const [refreshVersion, setRefreshVersion] = useState(0);
  const refresh = useCallback(() => setRefreshVersion((version) => version + 1), []);

  useEffect(() => {
    if (!enabled || !projectKey) return;

    const controller = new AbortController();
    let timer: number | undefined;
    const pending = { scope, loading: true, components: EMPTY_COMPONENTS, error: "" };
    setState((current) => current?.scope === scope ? { ...current, loading: true } : pending);

    async function poll() {
      try {
        const result = await fetchScopedUnityReadiness(endpoint, projectPath, controller.signal);
        if (controller.signal.aborted) return;
        if (!result.ok || normalizeProjectPathKey(result.projectPath) !== projectKey) {
          throw new Error("VRCForge did not confirm Unity status for this project.");
        }
        setState({ scope, loading: false, components: result.components, error: "" });
      } catch (cause) {
        if (controller.signal.aborted) return;
        const error = cause instanceof Error ? cause.message : String(cause);
        setState({ scope, loading: false, components: EMPTY_COMPONENTS, error });
      } finally {
        if (!controller.signal.aborted) timer = window.setTimeout(poll, POLL_DELAY_MS);
      }
    }

    void poll();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [enabled, endpoint, projectKey, projectPath, refreshVersion, scope]);

  const current = enabled && state?.scope === scope ? state : undefined;
  return {
    components: current?.components ?? EMPTY_COMPONENTS,
    loading: enabled && Boolean(projectKey) && (current?.loading ?? true),
    error: current?.error ?? "",
    refresh,
  };
}
