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

const MAX_IMAGE_CACHE_ENTRIES = 64;
const imageCache = new Map<string, string>();
const inFlightReads = new Map<string, { promise: Promise<string>; subscribers: number; controller: AbortController }>();

function cacheKey(context: Readonly<ChatResourceImageScope>, uri: string): string {
  return JSON.stringify([
    hasTauriInternals() ? "tauri" : "http",
    context.endpoint,
    context.chatId,
    context.projectPath,
    context.sessionId,
    context.clientTurnId,
    uri,
  ]);
}

function storeInCache(key: string, dataUrl: string): void {
  imageCache.delete(key);
  imageCache.set(key, dataUrl);
  while (imageCache.size > MAX_IMAGE_CACHE_ENTRIES) {
    const oldest = imageCache.keys().next().value;
    if (oldest === undefined) break;
    imageCache.delete(oldest);
  }
}

export function peekChatResourceImageCache(
  context: Readonly<ChatResourceImageScope>,
  uri: string,
): string | undefined {
  const key = cacheKey(context, uri);
  const cached = imageCache.get(key);
  if (cached !== undefined) {
    imageCache.delete(key);
    imageCache.set(key, cached);
  }
  return cached;
}

export function evictChatResourceImageCache(
  context: Readonly<ChatResourceImageScope>,
  uri: string,
): void {
  imageCache.delete(cacheKey(context, uri));
}

export function clearChatResourceImageCache(): void {
  imageCache.clear();
  for (const entry of inFlightReads.values()) entry.controller.abort();
  inFlightReads.clear();
}

async function fetchChatResourceImage(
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

export async function loadChatResourceImage(
  context: Readonly<ChatResourceImageScope>,
  uri: string,
  signal: AbortSignal,
): Promise<string> {
  if (signal.aborted) throw new DOMException("Aborted", "AbortError");
  const key = cacheKey(context, uri);
  const cached = imageCache.get(key);
  if (cached !== undefined) {
    storeInCache(key, cached);
    return cached;
  }
  let active = inFlightReads.get(key);
  if (!active) {
    const controller = new AbortController();
    const promise = fetchChatResourceImage(context, uri, controller.signal)
      .then((dataUrl) => {
        if (!controller.signal.aborted) storeInCache(key, dataUrl);
        return dataUrl;
      })
      .finally(() => {
        if (inFlightReads.get(key)?.controller === controller) inFlightReads.delete(key);
      });
    active = { promise, subscribers: 0, controller };
    inFlightReads.set(key, active);
  }
  const shared = active;
  shared.subscribers += 1;
  return new Promise<string>((resolve, reject) => {
    let settled = false;
    const onAbort = () => {
      if (settled) return;
      settled = true;
      shared.subscribers -= 1;
      if (shared.subscribers <= 0) {
        // A replacement row can ask again before this cancelled read settles.
        if (inFlightReads.get(key) === shared) inFlightReads.delete(key);
        shared.controller.abort();
      }
      reject(new DOMException("Aborted", "AbortError"));
    };
    signal.addEventListener("abort", onAbort, { once: true });
    shared.promise.then(
      (value) => {
        if (settled) return;
        settled = true;
        signal.removeEventListener("abort", onAbort);
        resolve(value);
      },
      (error) => {
        if (settled) return;
        settled = true;
        signal.removeEventListener("abort", onAbort);
        reject(error);
      },
    );
  });
}
