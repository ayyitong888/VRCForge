export function runtimeSessionForCapture(uri: string): string | null {
  try {
    const parsed = new URL(uri);
    if (parsed.protocol !== "vrcforge:" || parsed.username || parsed.password || parsed.port || parsed.hash) return null;
    const validSceneCapture = parsed.hostname === "scene-capture-preview"
      && /^\/[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(parsed.pathname);
    const validRuntimeObservation = parsed.hostname === "runtime-observation"
      && /^\/[0-9a-f]{32}\/frames\/[0-9]+$/i.test(parsed.pathname);
    if (!validSceneCapture && !validRuntimeObservation) return null;
    const query = parsed.searchParams;
    const store = /^[0-9a-f]{32}$/i;
    if (!/^[1-9][0-9]*$/.test(query.get("revision") || "") || !store.test(query.get("store") || "")) return null;
    if (query.has("projectStore") && !store.test(query.get("projectStore") || "")) return null;
    if (query.size !== (query.has("projectStore") ? 4 : 3)) return null;
    const context = query.get("context") || "";
    return context.startsWith("runtime:") ? context.slice("runtime:".length) || null : null;
  } catch {
    return null;
  }
}
