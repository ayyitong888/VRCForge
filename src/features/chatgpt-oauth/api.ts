import { hasTauriInternals, invokeTauriWithAbort, requestJson } from "../../lib/api/http";

export type ChatGptOAuthAccount = {
  id: string;
  label: string;
  email: string;
  connected: boolean;
};

export type ChatGptOAuthStatus = {
  accounts: ChatGptOAuthAccount[];
  pending: boolean;
  error: string;
  activeAccountId?: string | null;
  activeModel?: string | null;
  activeThinkingLevel?: string | null;
  activeFastMode?: boolean;
};

export type ChatGptOAuthModel = {
  id: string;
  name: string;
  supportedReasoningLevels?: Array<{ effort: string; description?: string }>;
  defaultReasoningLevel?: string | null;
  supportsFastMode?: boolean;
};

export type ChatGptOAuthModels = {
  models: ChatGptOAuthModel[];
};

export type ChatGptOAuthLogoutResult = {
  revoked: boolean;
};

type ComposerCatalog = ChatGptOAuthModels & { accountId: string };
let composerCatalog: (ComposerCatalog & { endpoint: string; credentialFingerprint: string }) | undefined;

export function getCachedChatGptOAuthComposerCatalog(endpoint: string, credentialFingerprint: string) {
  return credentialFingerprint && composerCatalog?.endpoint === endpoint
    && composerCatalog.credentialFingerprint === credentialFingerprint ? composerCatalog : undefined;
}

export async function loadChatGptOAuthComposerCatalog(
  endpoint: string,
  model: string,
  credentialFingerprint: string,
  signal: AbortSignal,
): Promise<ComposerCatalog | null> {
  const status = await fetchChatGptOAuthStatus(endpoint, signal);
  const accountId = status.activeAccountId;
  if (!accountId || status.activeModel !== model || !status.accounts.some(account => account.id === accountId && account.connected)) {
    return null;
  }
  const { models } = await fetchChatGptOAuthModels(endpoint, accountId, signal);
  const catalog = { accountId, models };
  if (credentialFingerprint && !signal.aborted) composerCatalog = { ...catalog, endpoint, credentialFingerprint };
  return catalog;
}

export async function fetchChatGptOAuthStatus(
  endpoint: string,
  signal?: AbortSignal,
): Promise<ChatGptOAuthStatus> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("chatgpt_oauth_status", { request: { timeoutMs: 5000 } }, signal);
  }
  return requestJson<ChatGptOAuthStatus>(`${endpoint}/api/chatgpt/status`, { signal, timeoutMs: 5000 });
}

export async function beginChatGptOAuthLogin(
  endpoint: string,
  accountId = "",
  signal?: AbortSignal,
): Promise<void> {
  if (hasTauriInternals()) {
    await invokeTauriWithAbort<void>("chatgpt_oauth_login", {
      request: { accountId, timeoutMs: 15000 },
    }, signal);
    return;
  }

  const authWindow = window.open("about:blank", "_blank");
  if (!authWindow) {
    throw new Error("The browser blocked the ChatGPT sign-in window.");
  }
  authWindow.opener = null;
  try {
    const response = await requestJson<{ authorizationUrl: string }>(`${endpoint}/api/chatgpt/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ account_id: accountId || "" }),
      signal,
      timeoutMs: 15000,
    });
    authWindow.location.replace(validateChatGptAuthorizationUrl(response.authorizationUrl));
  } catch (cause) {
    authWindow.close();
    throw cause;
  }
}

export async function cancelChatGptOAuthLogin(endpoint: string): Promise<void> {
  if (hasTauriInternals()) {
    await invokeTauriWithAbort<void>("chatgpt_oauth_cancel", { request: { timeoutMs: 10000 } });
    return;
  }
  await requestJson<unknown>(`${endpoint}/api/chatgpt/cancel`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
    timeoutMs: 10000,
  });
}

export async function logoutChatGptOAuthAccount(
  endpoint: string,
  accountId: string,
): Promise<ChatGptOAuthLogoutResult> {
  const result = hasTauriInternals()
    ? await invokeTauriWithAbort<ChatGptOAuthLogoutResult>("chatgpt_oauth_logout", {
      request: { accountId, timeoutMs: 15000 },
    })
    : await requestJson<ChatGptOAuthLogoutResult>(`${endpoint}/api/chatgpt/logout`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ account_id: accountId }),
      timeoutMs: 15000,
    });
  if (composerCatalog?.endpoint === endpoint && composerCatalog.accountId === accountId) composerCatalog = undefined;
  return result;
}

export async function fetchChatGptOAuthModels(
  endpoint: string,
  accountId: string,
  signal?: AbortSignal,
): Promise<ChatGptOAuthModels> {
  const result = hasTauriInternals()
    ? await invokeTauriWithAbort<ChatGptOAuthModels>("chatgpt_oauth_models", {
      request: { accountId, timeoutMs: 30000 },
    }, signal)
    : await requestJson<ChatGptOAuthModels>(`${endpoint}/api/chatgpt/models`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ account_id: accountId }),
      signal,
      timeoutMs: 30000,
    });
  if (!signal?.aborted && composerCatalog?.endpoint === endpoint && composerCatalog.accountId === accountId) {
    composerCatalog = { ...composerCatalog, models: result.models };
  }
  return result;
}

export async function activateChatGptOAuthModel(
  endpoint: string,
  accountId: string,
  model: string,
  thinkingLevel = "",
  fastMode?: boolean,
): Promise<void> {
  if (hasTauriInternals()) {
    await invokeTauriWithAbort<void>("chatgpt_oauth_activate", {
      request: { accountId, model, thinkingLevel, fastMode, timeoutMs: 30000 },
    });
    return;
  }
  await requestJson<unknown>(`${endpoint}/api/chatgpt/activate`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ account_id: accountId, model, thinking_level: thinkingLevel, fast_mode: fastMode }),
    timeoutMs: 30000,
  });
}

export function validateChatGptAuthorizationUrl(raw: string): string {
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    throw new Error("ChatGPT returned an invalid sign-in URL.");
  }
  if (
    url.origin !== "https://auth.openai.com"
    || url.pathname !== "/api/accounts/authorize"
    || url.username
    || url.password
    || url.hash
  ) {
    throw new Error("ChatGPT returned an unsupported sign-in URL.");
  }
  return url.toString();
}
