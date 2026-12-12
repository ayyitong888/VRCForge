import { useRef } from "react";
import { DEVELOPER_OPTIONS_ENABLED_KEY } from "../../../lib/app-preferences";

export function useChatStorageQueue() {
  const chatsSaveQueueRef = useRef<Promise<void>>(Promise.resolve());
  const chatsStorageOperationSequenceRef = useRef(0);
  const chatsStorageQueueDepthRef = useRef(0);
  function traceChatStorage(stage: "enqueued" | "started" | "resolved" | "failed", details: {
    operationId: number;
    kind: string;
    queueDepth: number;
    queueWaitMs?: number;
    durationMs?: number;
    errorType?: string;
  }) {
    try {
      if (window.localStorage.getItem(DEVELOPER_OPTIONS_ENABLED_KEY) !== "true") return;
      console.debug("[vrcforge:chat-storage]", {
        stage,
        timestamp: new Date().toISOString(),
        ...details,
      });
    } catch {
      // Storage diagnostics must never affect serialized chat persistence.
    }
  }

  function enqueueChatStorageOperation<T>(operation: () => Promise<T>, kind = "storage"): Promise<T> {
    const operationId = ++chatsStorageOperationSequenceRef.current;
    const enqueuedAt = performance.now();
    chatsStorageQueueDepthRef.current += 1;
    traceChatStorage("enqueued", { operationId, kind, queueDepth: chatsStorageQueueDepthRef.current });
    const pending = chatsSaveQueueRef.current.catch(() => undefined).then(async () => {
      chatsStorageQueueDepthRef.current = Math.max(0, chatsStorageQueueDepthRef.current - 1);
      const startedAt = performance.now();
      traceChatStorage("started", {
        operationId,
        kind,
        queueDepth: chatsStorageQueueDepthRef.current,
        queueWaitMs: startedAt - enqueuedAt,
      });
      try {
        const result = await operation();
        traceChatStorage("resolved", {
          operationId,
          kind,
          queueDepth: chatsStorageQueueDepthRef.current,
          durationMs: performance.now() - startedAt,
        });
        return result;
      } catch (cause) {
        traceChatStorage("failed", {
          operationId,
          kind,
          queueDepth: chatsStorageQueueDepthRef.current,
          durationMs: performance.now() - startedAt,
          errorType: cause instanceof Error ? cause.name : typeof cause,
        });
        throw cause;
      }
    });
    chatsSaveQueueRef.current = pending.then(() => undefined, () => undefined);
    return pending;
  }

  return enqueueChatStorageOperation;
}
