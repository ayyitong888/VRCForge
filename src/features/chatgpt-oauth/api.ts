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

type ComposerCatalog = {
  accountId: string;
  models: Array<{ id: string; supportedReasoningLevels?: Array<{ effort: string }> }>;
};
let composerCatalog: { endpoint: string; credentialFingerprint: string; catalog: ComposerCatalog } | undefined;

function composerCatalogKeyPrefix(endpoint: string) {
  return `vrcforge_chatgpt_composer_catalog_v1:${JSON.stringify(endpoint)}:`;
}

function readStoredComposerCatalog(key: string): ComposerCatalog | undefined {
  try {
    const value = JSON.parse(window.localStorage.getItem(key) || "null") as ComposerCatalog | null;
    if (!value || typeof value.accountId !== "string" || !value.accountId || !Array.isArray(value.models)) return;
    if (!value.models.every(model => typeof model?.id === "string" && (model.supportedReasoningLevels === undefined
      || Array.isArray(model.supportedReasoningLevels) && model.supportedReasoningLevels.every(level => typeof level?.effort === "string")))) return;
    return value;
  } catch {
    // The live catalog still works when browser storage is unavailable.
  }
}

function saveComposerCatalog(endpoint: string, credentialFingerprint: string, catalog: ComposerCatalog) {
  if (!credentialFingerprint) return;
  composerCatalog = { endpoint, credentialFingerprint, catalog };
  try {
    const { accountId, models } = catalog;
    window.localStorage.setItem(composerCatalogKeyPrefix(endpoint) + credentialFingerprint, JSON.stringify({
      accountId,
      models: models.map(({ id, supportedReasoningLevels }) => ({
        id, supportedReasoningLevels: supportedReasoningLevels?.map(({ effort }) => ({ effort })),
      })),
    }));
  } catch {
    // Keep the in-memory catalog when browser storage is unavailable.
  }
}

function clearComposerCatalog(endpoint: string, credentialFingerprint: string) {
  if (composerCatalog?.endpoint === endpoint && composerCatalog.credentialFingerprint === credentialFingerprint) {
    composerCatalog = undefined;
  }
  try {
    window.localStorage.removeItem(composerCatalogKeyPrefix(endpoint) + credentialFingerprint);
  } catch { /* The exact scope is no longer in memory. */ }
}

export function getCachedChatGptOAuthComposerCatalog(endpoint: string, credentialFingerprint: string) {
  if (!endpoint || !credentialFingerprint) return;
  if (composerCatalog?.endpoint === endpoint && composerCatalog.credentialFingerprint === credentialFingerprint) {
    return { catalog: composerCatalog.catalog, needsRefresh: false };
  }
  const catalog = readStoredComposerCatalog(composerCatalogKeyPrefix(endpoint) + credentialFingerprint);
  return catalog ? { catalog, needsRefresh: true } : undefined;
}

export async function loadChatGptOAuthComposerCatalog(
  endpoint: string,
  model: string,
  credentialFingerprint: string,
  signal: AbortSignal,
  cachedAccountId?: string,
): Promise<ComposerCatalog | null> {
  const status = await fetchChatGptOAuthStatus(endpoint, signal);
  const accountId = status.activeAccountId;
  if (!accountId || (cachedAccountId && accountId !== cachedAccountId)
    || !status.accounts.some(account => account.id === accountId && account.connected)) {
    if (!signal.aborted && cachedAccountId) clearComposerCatalog(endpoint, credentialFingerprint);
    return null;
  }
  if (status.activeModel !== model) return null;
  if (!cachedAccountId && /^[a-f0-9]{64}$/.test(credentialFingerprint)) {
    // Bootstrap and OAuth status can straddle an account switch. Bind a new
    // cache entry to the account whose ID the runtime fingerprinted.
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(accountId));
    const accountFingerprint = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
    if (accountFingerprint !== credentialFingerprint || signal.aborted) return null;
  }
  const { models } = await fetchChatGptOAuthModels(endpoint, accountId, signal);
  const catalog = { accountId, models };
  if (!signal.aborted) saveComposerCatalog(endpoint, credentialFingerprint, catalog);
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
  if (composerCatalog?.endpoint === endpoint && composerCatalog.catalog.accountId === accountId) composerCatalog = undefined;
  try {
    const prefix = composerCatalogKeyPrefix(endpoint);
    for (let index = window.localStorage.length - 1; index >= 0; index -= 1) {
      const key = window.localStorage.key(index);
      if (key?.startsWith(prefix) && readStoredComposerCatalog(key)?.accountId === accountId) {
        window.localStorage.removeItem(key);
      }
    }
  } catch { /* Logout has already completed. */ }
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
  if (!signal?.aborted && composerCatalog?.endpoint === endpoint && composerCatalog.catalog.accountId === accountId) {
    saveComposerCatalog(endpoint, composerCatalog.credentialFingerprint, { accountId, models: result.models });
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
