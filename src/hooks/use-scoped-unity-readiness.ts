import { useCallback, useEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { invoke } from "@tauri-apps/api/core";

import { fetchScopedUnityReadiness, type DoctorUnityReadiness, type ScopedUnityReadiness } from "../lib/api";
import { normalizeProjectPathKey } from "../lib/project-path";

const POLL_DELAY_MS = 5000;
const EMPTY_COMPONENTS: ScopedUnityReadiness["components"] = {};

type ProjectReadiness = {
  scope: string;
  loading: boolean;
  components: ScopedUnityReadiness["components"];
  error: string;
};

function readUnitySidebar(projectKey: string) {
  const aside = document.querySelector<HTMLElement>("aside[data-vrcforge-project-path]");
  if (document.hidden || !aside || aside.closest("[inert], [hidden]")) return { panel: "hidden" };
  if (normalizeProjectPathKey(aside.dataset.vrcforgeProjectPath) !== projectKey) return { panel: "different_project" };
  const notice = aside.querySelector<HTMLElement>("[data-unity-readiness]")?.dataset.unityReadiness ?? "none";
  const row = aside.querySelector<HTMLElement>('[data-vrcforge-status="unity"]');
  // RuntimeSection keeps the children of collapsed sections mounted.
  if (!row || row.closest("[hidden]")) return { panel: "collapsed", notice };
  return { panel: "visible", notice, status: row.dataset.vrcforgeUnityRowStatus };
}

export function useScopedUnityReadiness(endpoint: string, projectPath: string, enabled: boolean) {
  const projectKey = normalizeProjectPathKey(projectPath);
  const scope = `${endpoint}\n${projectKey}`;
  const [state, setState] = useState<ProjectReadiness>();
  const [refreshVersion, setRefreshVersion] = useState(0);
  const revision = useRef(0);
  const refresh = useCallback(() => setRefreshVersion((version) => version + 1), []);

  useEffect(() => {
    if (!enabled || !projectKey) return;

    const controller = new AbortController();
    let timer: number | undefined;
    const pending = { scope, loading: true, components: EMPTY_COMPONENTS, error: "" };
    setState((current) => current?.scope === scope ? { ...current, loading: true } : pending);

    async function poll() {
      const pollRevision = revision.current;
      try {
        const result = await fetchScopedUnityReadiness(endpoint, projectPath, controller.signal);
        if (controller.signal.aborted) return;
        if (!result.ok || normalizeProjectPathKey(result.projectPath) !== projectKey) {
          throw new Error("VRCForge did not confirm Unity status for this project.");
        }
        if (pollRevision === revision.current) setState({ scope, loading: false, components: result.components, error: "" });
      } catch (cause) {
        if (controller.signal.aborted) return;
        const error = cause instanceof Error ? cause.message : String(cause);
        if (pollRevision === revision.current) setState({ scope, loading: false, components: EMPTY_COMPONENTS, error });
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

  const applyDoctorReadiness = useCallback(({ projectPath: target, components, requestId }: DoctorUnityReadiness) => {
    const sameProject = projectKey && normalizeProjectPathKey(target) === projectKey;
    const apply = () => {
      revision.current += 1; // Ignore any older in-flight poll, including its error.
      setState({ scope, loading: false, components, error: "" });
    };
    if (!requestId) {
      if (sameProject) apply();
      return;
    }

    // The desktop event needs a receipt from this commit, even for consecutive Doctor reads.
    const previous = sameProject && enabled ? readUnitySidebar(projectKey) : undefined;
    if (sameProject) flushSync(apply);
    const current = !sameProject ? { panel: "different_project" }
      : enabled ? readUnitySidebar(projectKey) : { panel: "hidden" };
    const body = {
      requestId, projectPath: target, panel: current.panel,
      previousNotice: previous?.notice, currentNotice: current.notice,
      previousStatus: previous?.status, currentStatus: current.status,
    };
    void invoke("acknowledge_doctor_sidebar", { request: { body } }).catch(() => undefined);
  }, [enabled, projectKey, scope]);

  const current = enabled && state?.scope === scope ? state : undefined;
  return {
    components: current?.components ?? EMPTY_COMPONENTS,
    loading: enabled && Boolean(projectKey) && (current?.loading ?? true),
    error: current?.error ?? "",
    refresh,
    applyDoctorReadiness,
  };
}
