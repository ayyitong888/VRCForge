import { hasTauriInternals, invokeTauriWithAbort, requestJson } from "./http";

export type McpApproval = "ask" | "mode";

export type McpServer = {
  name: string;
  type: "stdio" | "http" | "invalid";
  invalidName?: boolean;
  enabled: boolean;
  status: "disabled" | "connecting" | "authorizing" | "connected" | "error";
  error?: string;
  oauthSignedIn?: boolean;
  capabilities?: string[];
  tools: { name: string; description: string }[];
  readOnlyTools: string[];
  approvalPolicy?: McpApproval;
  toolApprovals?: Record<string, McpApproval>;
  startupTimeoutSeconds?: number;
  callTimeoutSeconds?: number;
  command?: string;
  args?: string[];
  url?: string;
  envKeys: string[];
  headerKeys: string[];
};

type Config = { startupTimeoutSeconds?: number | null; callTimeoutSeconds?: number | null } & (
  | { type: "stdio"; command: string; args: string[]; env?: Record<string, string> }
  | { type: "http"; url: string; headers?: Record<string, string> }
);

export type McpAction =
  | { action: "save"; name: string; config: Config }
  | { action: "trust"; name: string; readOnlyTools: string[]; approvalPolicy: McpApproval; toolApprovals: Record<string, McpApproval> }
  | { action: "import"; mcpServers: Record<string, unknown> }
  | { action: "enable" | "disable" | "login" | "logout" | "retry" | "remove"; name: string };

type McpResponse = { ok: true; servers: McpServer[] };

export function requestMcpServers(endpoint: string, action?: McpAction, signal?: AbortSignal): Promise<McpResponse> {
  if (hasTauriInternals()) {
    return action
      ? invokeTauriWithAbort("update_mcp_client", { request: action }, signal)
      : invokeTauriWithAbort("fetch_mcp_client", {}, signal);
  }
  return requestJson(`${endpoint}/api/app/mcp-client`, action ? {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(action), signal,
  } : { signal });
}
