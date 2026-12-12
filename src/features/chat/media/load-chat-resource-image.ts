import { hasTauriInternals, invokeTauriWithAbort, requestJson } from "../../../lib/api/http";

export type ChatResourceImageScope = {
  endpoint: string;
  chatId: string;
  projectPath: string;
  sessionId: string;
  clientTurnId: string;
};

type ChatResourceImagePayload = {
  uri: string;
  mimeType: string;
  sha256: string;
  pngBase64: string;
};

export async function loadChatResourceImage(
  context: Readonly<ChatResourceImageScope>,
  uri: string,
  signal: AbortSignal,
): Promise<string> {
  const body = {
    uri,
    chatId: context.chatId,
    projectPath: context.projectPath,
    sessionId: context.sessionId,
    clientTurnId: context.clientTurnId,
  };
  const result = hasTauriInternals()
    ? await invokeTauriWithAbort<ChatResourceImagePayload>("fetch_agent_resource_image", {
        request: { body, timeoutMs: 10_000 },
      }, signal)
    : await requestJson<ChatResourceImagePayload>(`${context.endpoint}/api/app/agent/resource-image`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
        timeoutMs: 10_000,
        signal,
      });
  if (result.uri !== uri || result.mimeType !== "image/png" || !/^[0-9a-f]{64}$/i.test(result.sha256) || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(result.pngBase64) || result.pngBase64.length > 1_400_000) {
    throw new Error("Invalid authenticated chat image response.");
  }
  return `data:image/png;base64,${result.pngBase64}`;
}
