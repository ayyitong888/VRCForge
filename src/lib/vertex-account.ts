import { hasTauriInternals, invokeTauriWithAbort, requestJson } from "./api/http";

export type VertexAccount = { projectId: string; configured: boolean; credentialFingerprint: string };

export function parseVertexProjectLocation(value: string): { projectId: string; region: string } {
  const parts = value.replace(/,/g, ";").split(";");
  const projectId = parts.find((part) => /^(project|project_id)\s*=/i.test(part))?.split("=").slice(1).join("=").trim()
    ?? (!value.includes("=") ? value.split("/", 2)[0]?.trim() ?? "" : "");
  const region = parts.find((part) => /^(location|region)\s*=/i.test(part))?.split("=").slice(1).join("=").trim()
    ?? (!value.includes("=") && value.includes("/") ? value.split("/", 2)[1]?.trim() ?? "" : "us-central1");
  return { projectId, region };
}

export function formatVertexProjectLocation(projectId: string, region: string): string {
  return `project=${projectId.trim()};location=${region.trim()}`;
}

export function updateVertexAccount(endpoint: string, serviceAccountJson: string | null): Promise<VertexAccount> {
  const request = serviceAccountJson === null ? { action: "clear" } : { action: "import", serviceAccountJson };
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<VertexAccount>("update_vertex_account", { request });
  }
  return requestJson<VertexAccount>(`${endpoint}/api/config/vertex-account`, {
    method: "POST",
    redirect: "error",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
  });
}
