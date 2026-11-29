import { invoke } from "@tauri-apps/api/core";
import { isDesktopLoopbackApiUrl } from "../desktop-routing";

export class AgentTurnDeliveryUnconfirmedError extends Error {
  readonly name = "AgentTurnDeliveryUnconfirmedError";
}

export class ApiError extends Error {
  public readonly code?: string;
  public readonly status: number;
  public readonly detail?: unknown;
  public readonly failureChannel?: "hardError" | "businessStatus";

  constructor(
    message: string,
    status: number,
    detail?: unknown,
    code?: string,
    failureChannel?: ApiError["failureChannel"],
  ) {
    const schema = runtimeErrorSchema(detail);
    super(schema ? schema.message || `HTTP ${status}` : message);
    this.status = status;
    this.detail = detail;
    this.code = schema?.code ?? code;
    this.failureChannel = schema?.failureChannel ?? failureChannel;
  }
}

export function isReadOnlySessionError(cause: unknown): boolean {
  const code = "session_context_read_only";
  if (cause === code) return true;
  if (!(cause instanceof ApiError) || cause.status !== 409) return false;
  const detail = cause.detail;
  return cause.code === code || cause.message === code || Boolean(detail && typeof detail === "object"
    && "causeCode" in detail && detail.causeCode === code);
}

type RuntimeErrorSchema = { schema: string; code: string; message: string; failureChannel?: ApiError["failureChannel"] };

/** Detect the unified runtime error schema in an HTTP error detail. */
function runtimeErrorSchema(detail: unknown): RuntimeErrorSchema | undefined {
  if (!detail || typeof detail !== "object") return undefined;
  const envelope = detail as Partial<RuntimeErrorSchema> & {
    hardError?: Partial<RuntimeErrorSchema>; businessStatus?: Partial<RuntimeErrorSchema>;
  };
  const failureChannel = typeof envelope.hardError?.code === "string" ? "hardError"
    : typeof envelope.businessStatus?.code === "string" ? "businessStatus" : undefined;
  const candidate = failureChannel ? envelope[failureChannel]! : envelope;
  if (!failureChannel && candidate.schema !== "vrcforge.runtime_error.v1") return undefined;
  if (typeof candidate.code !== "string" || !candidate.code) return undefined;
  return {
    schema: "vrcforge.runtime_error.v1",
    code: candidate.code,
    message: typeof candidate.message === "string" ? candidate.message : "",
    failureChannel,
  };
}

let appSessionToken = "";

export function setAppSessionToken(token: string) {
  appSessionToken = token.trim();
}

/** Session auth headers for raw (non-JSON) requests that bypass requestJson. */
export function appSessionAuthHeaders(): Record<string, string> {
  return appSessionToken ? { Authorization: `Bearer ${appSessionToken}` } : {};
}

type JsonRequestInit = RequestInit & { timeoutMs?: number; preferTauriIpc?: boolean };

export async function requestJson<T>(url: string, init: JsonRequestInit = {}): Promise<T> {
  const controller = new AbortController();
  const timeoutMs = init.timeoutMs ?? 30000;
  const onExternalAbort = () => controller.abort(init.signal?.reason);
  if (init.signal?.aborted) {
    controller.abort(init.signal.reason);
  } else {
    init.signal?.addEventListener("abort", onExternalAbort, { once: true });
  }
  const timeout = timeoutMs > 0 ? window.setTimeout(() => controller.abort(), timeoutMs) : undefined;
  const headers = new Headers(init.headers);
  if (appSessionToken && !headers.has("Authorization")) {
    headers.set("Authorization", `Bearer ${appSessionToken}`);
  }
  let response: Response;
  let text = "";
  try {
    const { timeoutMs: _timeoutMs, preferTauriIpc: _preferTauriIpc, ...fetchInit } = init;
    const tauriLocalApiRequest = isTauriLocalApiUrl(url);
    if (tauriLocalApiRequest) {
      throw new ApiError("This desktop route has not been migrated to a typed IPC command.", 0);
    }
    response = await fetch(url, { ...fetchInit, headers, signal: controller.signal });
    text = await response.text();
  } catch (cause) {
    if (cause instanceof ApiError) {
      throw cause;
    }
    if (cause instanceof DOMException && cause.name === "AbortError") {
      if (init.signal?.aborted) {
        throw new ApiError("Request cancelled.", 0);
      }
      throw new ApiError(`Request timed out after ${timeoutMs / 1000}s`, 0, undefined, "runtime_transport_timeout", "hardError");
    }
    throw new ApiError(
      `VRCForge runtime is not reachable at ${runtimeOriginFromUrl(url)}. Use Retry to start the local backend, or open Doctor for logs and repair steps.`,
      0,
      cause instanceof Error ? cause.message : String(cause),
      "runtime_unreachable", "hardError",
    );
  } finally {
    if (timeout !== undefined) {
      window.clearTimeout(timeout);
    }
    init.signal?.removeEventListener("abort", onExternalAbort);
  }
  let payload: unknown = {};
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      const excerpt = text.slice(0, 300);
      throw new ApiError(`HTTP ${response.status}: response was not JSON`, response.status, excerpt);
    }
  }
  if (!response.ok) {
    const detail = typeof payload === "object" && payload ? (payload as { detail?: unknown }).detail : payload;
    throw new ApiError(typeof detail === "string" ? detail : `HTTP ${response.status}`, response.status, detail);
  }
  return payload as T;
}

function isTauriLocalApiUrl(url: string): boolean {
  return hasTauriInternals() && isDesktopLoopbackApiUrl(url);
}

export function hasTauriInternals(): boolean {
  return typeof window !== "undefined" && Boolean((window as unknown as { __TAURI_INTERNALS__?: unknown }).__TAURI_INTERNALS__);
}

type BackendJsonErrorEnvelope = {
  errorType: "backendJsonError";
  status: number;
  detail: string;
  code?: string;
  failureChannel?: ApiError["failureChannel"];
};

function parseBackendJsonErrorEnvelope(cause: unknown): BackendJsonErrorEnvelope | null {
  let candidate = cause;
  if (typeof candidate === "string" && candidate.length <= 2048 && candidate.trimStart().startsWith("{")) {
    try {
      candidate = JSON.parse(candidate);
    } catch {
      return null;
    }
  }
  if (!candidate || typeof candidate !== "object") {
    return null;
  }
  const envelope = candidate as Partial<BackendJsonErrorEnvelope>;
  if (
    envelope.errorType !== "backendJsonError"
    || typeof envelope.status !== "number"
    || !Number.isInteger(envelope.status)
    || envelope.status < 0
    || envelope.status > 599
    || typeof envelope.detail !== "string"
  ) {
    return null;
  }
  const detail = envelope.detail.trim().slice(0, 500) || "VRCForge runtime request failed.";
  const code = typeof envelope.code === "string" && /^[a-z][a-z0-9_]{0,63}$/.test(envelope.code)
    ? envelope.code : undefined;
  const failureChannel = envelope.failureChannel === "hardError" || envelope.failureChannel === "businessStatus"
    ? envelope.failureChannel : undefined;
  return { errorType: "backendJsonError", status: envelope.status, detail, code, failureChannel };
}

export function normalizeTauriInvokeError(cause: unknown): unknown {
  if (cause instanceof ApiError) {
    return cause;
  }
  const envelope = parseBackendJsonErrorEnvelope(cause);
  if (!envelope) {
    return cause;
  }
  return new ApiError(envelope.detail, envelope.status, envelope.detail, envelope.code, envelope.failureChannel);
}

export function invokeTauriWithAbort<T>(command: string, args: Record<string, unknown>, signal?: AbortSignal): Promise<T> {
  if (!signal) {
    return invoke<T>(command, args).catch((error) => {
      throw normalizeTauriInvokeError(error);
    });
  }
  if (signal.aborted) {
    return Promise.reject(new ApiError("Request cancelled.", 0));
  }
  return new Promise<T>((resolve, reject) => {
    let settled = false;
    const cleanup = () => signal.removeEventListener("abort", onAbort);
    const onAbort = () => {
      if (settled) {
        return;
      }
      settled = true;
      cleanup();
      reject(new ApiError("Request cancelled.", 0));
    };
    signal.addEventListener("abort", onAbort, { once: true });
    invoke<T>(command, args)
      .then((value) => {
        if (!settled) {
          settled = true;
          cleanup();
          resolve(value);
        }
      })
      .catch((error) => {
        if (!settled) {
          settled = true;
          cleanup();
          reject(normalizeTauriInvokeError(error));
        }
      });
  });
}

function runtimeOriginFromUrl(url: string): string {
  try {
    const parsed = new URL(url);
    return `${parsed.protocol}//${parsed.host}`;
  } catch {
    return "the configured endpoint";
  }
}
