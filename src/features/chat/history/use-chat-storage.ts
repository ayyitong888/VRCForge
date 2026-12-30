import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { fetchChatCatalog, fetchChatRecord, saveChatRecord, type ChatCatalogEntry, type ChatRecoveryMarker, type ChatSaveReceipt, type ChatSourceRevision, type StoredChats } from "../../../lib/api";
import { deleteChatPermanentlyApi, reportChatStorageFailure } from "../../../lib/api/app";
import { ApiError } from "../../../lib/api/http";
import type { ProjectRecycleResult } from "../../../lib/api/project";
import { applyRevisionedChatUpdate } from "../../../lib/chat-compaction-state";
import { acknowledgeLocalChatInputs, readLocalChatInputs, removeLocalChatInputs, restoreLocalChatInputs } from "../../../lib/chat-local-inputs";
import { loadChatSidebarCache, removeChatFromSidebarCache, type ChatSidebarCacheEntry } from "../../../lib/chat-sidebar-cache";
import { buildChatStorageAcknowledgedBaseline, buildChatStoragePatches, completeChatItemOrder } from "../../../lib/chat-storage-delta";
import {
  chatDigestsFromPayload,
  chatMetadataShapesFromPayload,
  chatStorageValuesEqual,
  preserveConflictingChatCopies,
  reconcileChatStorage,
  shareChatSnapshot,
  snapshotChatFingerprints,
  snapshotChatValue,
  sourceRevisionsFromPayload,
  type ChatStorageBaseline,
} from "../../../lib/chat-storage-reconcile";
import {
  cacheChatContextUsageFast,
  filterPersistableChats,
  normalizeAgentItemTimeline,
  stripSupersededStreamingItems,
  withoutColdRecovery,
} from "../../../lib/chat-thread";
import { removeChatTranscriptCache } from "../../../lib/chat-transcript-cache";
import type { ChatThread, ConversationItem, ProjectType } from "../../../lib/chat-types";
import { releasedReply } from "../../../lib/chat-types";
import { latestChatReplyMarker } from "../../../lib/chat-unread";
import { materializeLiveTurns } from "../../../lib/live-chat-turn";
import { normalizeProjectPathKey } from "../../../lib/project-path";
import { isExternalRuntimeStream } from "../../../lib/runtime-stream-owner";
import { chatSidebarActivity } from "../../../lib/sidebar-view";

import { mergeContextChat } from "./context-chat";
import { normalizeStoredChatSnapshot } from "./stored-chat";
import { useChatStorageNotifications } from "./use-chat-storage-notifications";
import { useChatStorageQueue } from "./use-chat-storage-queue";

type ChatStorageLoadOutcome = {
  status: "ready" | "blocked" | "conflict" | "cancelled";
  chats: ChatThread[];
  shouldPersist: boolean;
};

type ChatStorageError = {
  kind: "save" | "conflict" | "blocked";
  message: string;
  ownerTitle?: string;
};

type ChatSaveFailure = {
  endpoint: string;
  version: number;
  cause: unknown;
  ownerTitle?: string;
};

type PendingChatSave = {
  endpoint: string;
  snapshot: ChatThread[];
  chatId: string;
  acknowledgedBaseline?: ChatThread;
  itemOrder?: string[];
  deleted?: boolean;
  saveVersion: number;
  request: Parameters<typeof saveChatRecord>[1];
  saveId: ReturnType<typeof globalThis.crypto.randomUUID>;
};

export function chatSaveErrorMessage(cause: unknown, fallback: string, translate: (key: string) => string): string {
  if (cause instanceof ApiError && cause.status === 409) {
    const code = chatStorageErrorCode(cause);
    if (code === "chat_store_recovery_required") {
      return translate("chat.sessionSaveBlocked");
    }
    return translate("chat.sessionSaveConflict");
  }
  return cause instanceof ApiError && cause.status === 413 ? translate("chat.saveTooLarge") : fallback;
}

function chatStorageErrorCode(cause: ApiError): string | undefined {
  if (cause.code) return cause.code;
  let detail = cause.detail;
  if (typeof detail === "string") {
    try {
      detail = JSON.parse(detail);
    } catch {
      return undefined;
    }
  }
  const record = detail as { code?: string; detail?: { code?: string } } | undefined;
  return record?.code || record?.detail?.code;
}

function projectDurableChatFingerprint(chat: ChatThread): unknown {
  return filterPersistableChats([chat])[0] ?? null;
}

export function projectAcknowledgedColdRecovery(
  current: ChatThread,
  submitted: ChatThread | undefined,
  refs: Array<Record<string, unknown>>,
): ChatThread {
  const ids = new Set(refs.map(ref => ref.itemId));
  let items = current.items;
  let submittedById: Map<string, ConversationItem> | undefined;
  for (const [index, item] of current.items.entries()) {
    if (!ids.has(item.id)) continue;
    const projected = withoutColdRecovery(item);
    if (projected === item) continue;
    if (submitted && current !== submitted) {
      submittedById ??= new Map(submitted.items.map(sent => [sent.id, sent]));
      if (!chatStorageValuesEqual(submittedById.get(item.id), item)) continue;
    }
    if (items === current.items) items = current.items.slice();
    items[index] = projected;
  }
  if (items === current.items && chatStorageValuesEqual(current.compactionRecoveryRefs ?? [], refs)) return current;
  return { ...current, items, compactionRecoveryRefs: refs as ChatThread["compactionRecoveryRefs"] };
}

function isStableChatSaveRejection(cause: unknown): cause is ApiError {
  return cause instanceof ApiError
    && cause.status >= 400 && cause.status < 500
    && ![408, 425, 429].includes(cause.status);
}

type ChatStorageParams = {
  initialChats: ChatThread[];
  visibleId: string;
  activeChatId: string;
  readDisplayedPage: () => ChatThread | null | undefined;
  forgetPage: (id: string) => void;
  onConflictCopies: (ids: ReadonlyMap<string, string>) => void;
  onDelete: (id: string) => void;
  onRecycle: (keys: ReadonlySet<string>, ids: ReadonlySet<string>) => void;
  endpoint: string;
  runtimeConnected: boolean;
  projectPrefsReady: boolean;
  projectPaths: string[];
  customProjectPaths: string[];
  activeProjectPath: string;
  setError: (message: string) => void;
};

export function useChatStorage({
  endpoint, runtimeConnected, projectPrefsReady, projectPaths, customProjectPaths, activeProjectPath,
  initialChats, visibleId, activeChatId, readDisplayedPage, forgetPage, onConflictCopies, onDelete, onRecycle, setError,
}: ChatStorageParams) {
  const { t } = useTranslation();
  const enqueueChatStorageOperation = useChatStorageQueue();
  // React alternates retain the previous state. Bodies have one current owner;
  // state changes notify readers using a numeric revision.
  const chatsRef = useRef<ChatThread[]>(initialChats);
  const [ownerVersion, setOwnerVersion] = useState(0);
  const setChats = useCallback((next: ChatThread[] | ((previous: ChatThread[]) => ChatThread[])) => {
    chatsRef.current = typeof next === "function" ? next(chatsRef.current) : next;
    setOwnerVersion(value => value + 1);
  }, []);
  const chats = chatsRef.current;
  const [sidebarCacheEntries, setSidebarCacheEntries] = useState<ChatSidebarCacheEntry[]>(() => loadChatSidebarCache());
  const [catalog, setCatalog] = useState<ChatCatalogEntry[] | null>(null);
  const [chatStorageLoadSucceeded, setChatStorageLoadSucceeded] = useState(false);
  const [chatStorageReady, setChatStorageReady] = useState(false);
  const [chatRecoveries, setChatRecoveries] = useState<ChatRecoveryMarker[]>([]);
  const [chatPersistenceBlocked, setChatPersistenceBlocked] = useState(false);
  const [resolvingChatStorageConflict, setResolvingChatStorageConflict] = useState(false);
  const [chatStorageError, setChatStorageError] = useState<ChatStorageError | null>(null);
  const [retryingChatStorage, setRetryingChatStorage] = useState(false);
  const [chatStorageRetryUnavailable, setChatStorageRetryUnavailable] = useState(false);

  const chatsLoadedRef = useRef(false);
  const restoredChatRequestKeyRef = useRef("");
  const dirtyOwnersRef = useRef(new Map<string, number>());
  const chatsSaveVersionRef = useRef(0);
  const chatSaveFailuresRef = useRef(new Map<string, ChatSaveFailure>());
  const unattributedChatSaveErrorRef = useRef<(ChatStorageError & { endpoint: string }) | null>(null);
  const chatStorageRetryRef = useRef<Promise<boolean> | null>(null);
  const chatTimestampCacheTimerRef = useRef<number | null>(null);
  const catalogRef = useRef<ChatCatalogEntry[]>([]);
  const pendingChatIdsRef = useRef<string[]>([]);
  const loadingChatsRef = useRef(new Map<string, Promise<ChatThread | undefined>>());
  const endpointRef = useRef(endpoint);
  endpointRef.current = endpoint;
  const chatsAutosavePendingRef = useRef<Promise<void> | null>(null);
  const chatsAutosaveRerunRequestedRef = useRef(false);
  const chatRestoreIntentKeyRef = useRef("");
  const chatRestoreInFlightKeysRef = useRef(new Set<string>());
  const chatRestoreMountedRef = useRef(true);
  const chatSourceRevisionsRef = useRef<ChatSourceRevision[]>([]);
  const loadedChatSourcesRef = useRef<Record<string, ChatSourceRevision>>({});
  const pendingChatSaveRef = useRef<PendingChatSave | null>(null);
  // The initial browser cache is an unsynchronized local candidate, not a
  // server baseline. An empty baseline preserves it as a local addition during
  // the first three-way merge instead of interpreting a missing server row as
  // a confirmed deletion.
  const chatBaselineFingerprintsRef = useRef<ChatStorageBaseline>({});
  const chatOrdersRef = useRef<Record<string, string[]>>({});
  const branchWrites = useRef(new Map<string, { branchEditId: string; restoreBranch: boolean; prefix: Set<string> }>());
  const pageOriginals = useRef(new WeakMap<ConversationItem, ConversationItem>());
  const visibleIdRef = useRef(visibleId);
  visibleIdRef.current = visibleId;
  const chatServerDigestsRef = useRef<Record<string, string> | undefined>(undefined);
  const chatServerMetadataShapesRef = useRef<Record<string, Record<string, unknown>> | undefined>(undefined);
  const chatPersistenceBlockedRef = useRef(false);
  // A concurrent-edit marker owns the visible error until the user resolves
  // the conflict. A queued debounce can still reject after the marker is set;
  // that generic rejection must not hide the reason the save was blocked.
  const chatStorageConflictRef = useRef(false);
  const chatStorageRecoveryBlockedRef = useRef(false);
  const chatDeletedIdsRef = useRef<Set<string>>(new Set());

  const activeChat = chats.find((chat) => chat.id === activeChatId) || null;
  const activeOrder = useActiveOwnerOrder(activeChat, chatBaselineFingerprintsRef.current[activeChatId], chatOrdersRef.current[activeChatId]);
  const trimCurrentOwner = useRef(trimOwner);
  trimCurrentOwner.current = trimOwner;
  useReleaseInactiveOwner(endpoint, visibleId, trimCurrentOwner);

  function trimOwner(id: string, keepTail: boolean) {
    const chat = getChatById(id);
    const baseline = chatBaselineFingerprintsRef.current[id];
    const order = chatOrdersRef.current[id];
    if (!chat || !baseline || !order) return;
    const keep = new Set(keepTail ? order.slice(-12) : []);
    const submitted = new Map(baseline.items.map(item => [item.id, item]));
    const pending = pendingChatSaveRef.current;
    if (pending?.chatId === id) {
      for (const item of pending.snapshot[0]?.items ?? []) {
        if (!chatStorageValuesEqual(item, submitted.get(item.id))) keep.add(item.id);
      }
    }
    const projected = filterPersistableChats([chat])[0];
    if (!projected) return;
    const liveTurnIds = new Set(chat.items.flatMap(item => item.type === "streaming" ? [item.clientTurnId] : []));
    // The next observed run can belong to an unanswered input or to a parked
    // parent whose continuation has its own CID and no user row.
    for (let index = projected.items.length - 1; index >= 0; index--) {
      const item = projected.items[index];
      if (item.type === "agent") {
        if (item.response.status === "parked" || item.response.timelineTruncated) keep.add(item.id);
        break;
      }
      if (item.type === "user" && item.clientTurnId) keep.add(item.id);
    }
    for (const item of projected.items) {
      if (!chatStorageValuesEqual(item, submitted.get(item.id)) || ownsRuntimeWork(item)
        || item.type === "user" && item.clientTurnId && liveTurnIds.has(item.clientTurnId)) keep.add(item.id);
      submitted.delete(item.id);
    }
    // An updater removed these rows. Their original values stay with the
    // pending edit until its save has been acknowledged.
    for (const item of submitted.values()) keep.add(item.id);
    const items = chat.items.filter(item => keep.has(item.id) || item.type === "streaming");
    if (items.length === chat.items.length) return;
    const marker = latestChatReplyMarker(chat);
    const trimmed = filterOwnerAttachments({ ...chat, items, [releasedReply]: {
      marker, completed: chatSidebarActivity(chat) === "completed" ? marker : undefined,
    } });
    const baseItems = baseline.items.filter(item => keep.has(item.id));
    chatBaselineFingerprintsRef.current[id] = filterOwnerAttachments({ ...baseline, items: baseItems });
    if (pending?.chatId === id && pending.acknowledgedBaseline) {
      const retained = (row: ChatThread) => filterOwnerAttachments({ ...row, items: row.items.filter(item => keep.has(item.id)) });
      pending.acknowledgedBaseline = retained(pending.acknowledgedBaseline);
      pending.snapshot = pending.snapshot.map(retained);
    }
    chatsRef.current = chatsRef.current.map(row => row === chat ? trimmed : row);
    setChats(chatsRef.current);
  }

  useEffect(() => {
    chatRestoreMountedRef.current = true;
    return () => {
      chatRestoreMountedRef.current = false;
      if (chatTimestampCacheTimerRef.current) {
        window.clearTimeout(chatTimestampCacheTimerRef.current);
      }
    };
  }, []);

  function collectChatStorageProjectPaths(snapshot = chatsRef.current): string[] {
    const paths = [
      ...projectPaths,
      ...customProjectPaths,
      activeProjectPath,
      ...snapshot.map((chat) => chat.projectPath),
      ...catalogRef.current.map((chat) => chat.sourceProjectPath),
    ];
    const selected = new Map<string, string>();
    for (const value of paths) {
      const path = String(value || "").trim();
      if (!path) {
        continue;
      }
      selected.set(normalizeProjectPathKey(path) || path.toLowerCase(), path);
    }
    return [...selected.values()];
  }

  async function fetchLoadedChatSnapshot(
    projectPaths: string[],
    isCurrent: () => boolean = () => true,
    refetchChatId?: string,
  ): Promise<LoadedChatStorageSnapshot> {
    const response = await fetchChatCatalog(endpoint, projectPaths);
    if (!isCurrent()) return { ...response, path: "", exists: false, count: 0, chats: [], loadedSources: {} };
    const entries = new Map(response.entries.map((entry) => [entry.id, entry]));
    catalogRef.current = response.entries;
    pendingChatIdsRef.current = response.pendingChatIds;
    setCatalog(response.entries);
    const localInputs = await readLocalChatInputs(endpoint).catch(() => []);
    const ids = new Set([
      ...localInputs.map((input) => input.owner.id),
      ...Object.keys(chatBaselineFingerprintsRef.current),
      ...chatsRef.current.filter((chat) => entries.has(chat.id)).map((chat) => chat.id),
    ]);
    const sources = new Map(response.sources.map(source => [source.storeId, source]));
    const records = await Promise.all([...ids].map(async (id) => {
      const entry = entries.get(id);
      if (!entry) return null;
      const baseline = chatBaselineFingerprintsRef.current[id];
      const source = sources.get(entry.sourceStoreId);
      const loadedSource = loadedChatSourcesRef.current[id];
      const digest = chatServerDigestsRef.current?.[id];
      const shape = chatServerMetadataShapesRef.current?.[id];
      if (id !== refetchChatId && baseline && source?.exists && source.status === "ok" && source.digest
        && loadedSource?.storeId === source.storeId
        && loadedSource.digest === source.digest && digest && shape) {
        return { id, chats: [baseline], sourceRevision: source, chatDigests: { [id]: digest }, chatMetadataShapes: { [id]: shape } };
      }
      const ownerItems = [...new Set([...(baseline?.items ?? []).map(item => item.id),
        ...localInputs.filter(input => input.owner.id === id).map(input => input.item.id)])];
      const record = await fetchChatRecord(endpoint, id, entry.sourceProjectPath, { owner: true, ownerItems });
      return { ...record, id };
    }));
    const bodies = records.flatMap((record) => record?.chats ?? []);
    const digests = Object.assign({}, ...records.map((record) => record?.chatDigests));
    const shapes = Object.assign({}, ...records.map((record) => record?.chatMetadataShapes));
    const loadedSources = Object.fromEntries(records.flatMap(record => record?.sourceRevision
      ? [[record.id, record.sourceRevision]] : []));
    return {
      ...response,
      path: "",
      exists: true,
      chats: bodies,
      count: bodies.length,
      chatDigests: digests,
      chatMetadataShapes: shapes,
      loadedSources,
      itemOrders: Object.fromEntries(records.flatMap(record => record && "itemOrder" in record && record.itemOrder
        ? [[record.id, record.itemOrder]] : [])),
    };
  }

  function mergeSourceRevisions(revisions: ChatSourceRevision[]) {
    const merged = new Map(chatSourceRevisionsRef.current.map((revision) => [revision.storeId, revision]));
    for (const revision of revisions) merged.set(revision.storeId, revision);
    chatSourceRevisionsRef.current = [...merged.values()];
  }

  function revisionsForSave(chatId: string) {
    // Reading another chat in the same store must not advance this owner's If-Match token.
    const read = loadedChatSourcesRef.current[chatId];
    return read ? chatSourceRevisionsRef.current.map(source => source.storeId === read.storeId ? read : source)
      : chatSourceRevisionsRef.current;
  }

  async function loadChatOwner(chatId: string): Promise<ChatThread | undefined> {
    const existing = getChatById(chatId);
    if (existing) return existing;
    const entry = catalogRef.current.find((row) => row.id === chatId);
    if (!entry) return undefined;
    const key = JSON.stringify([endpoint, chatId, entry.sourceStoreId, entry.sourceProjectPath]);
    const pending = loadingChatsRef.current.get(key);
    if (pending) return pending;
    const loading = fetchChatRecord(endpoint, chatId, entry.sourceProjectPath, { owner: true }).then((result) => {
      const loaded = getChatById(chatId);
      if (loaded) return loaded;
      const normalized = normalizeStoredChatSnapshot(result.chats, [], true);
      const chat = normalized.chats.find((record) => record.id === chatId);
      if (!chat || !chatRestoreMountedRef.current || endpointRef.current !== endpoint || chatDeletedIdsRef.current.has(chatId)) return undefined;
      if (!catalogRef.current.some((row) => row.id === chatId && row.sourceStoreId === entry.sourceStoreId
        && row.sourceProjectPath === entry.sourceProjectPath)) return undefined;
      if (!result.itemOrder) throw new Error("Chat storage omitted the acknowledged item order.");
      chatOrdersRef.current[chatId] = result.itemOrder;
      const digests = chatDigestsFromPayload(result.chatDigests, [chat]);
      const shapes = chatMetadataShapesFromPayload(result.chatMetadataShapes, [chat]);
      if (result.sourceRevision) {
        mergeSourceRevisions([result.sourceRevision]);
        loadedChatSourcesRef.current[chatId] = result.sourceRevision;
      }
      Object.assign(chatBaselineFingerprintsRef.current, snapshotChatFingerprints([chat], projectDurableChatFingerprint));
      preserveInterruptedCompactionBaselines(chatBaselineFingerprintsRef.current, normalized.interruptedCompactions);
      Object.assign(chatServerDigestsRef.current ??= {}, digests);
      Object.assign(chatServerMetadataShapesRef.current ??= {}, shapes);
      chatsRef.current = [...chatsRef.current, chat];
      setChats(chatsRef.current);
      if (visibleIdRef.current !== chatId) trimOwner(chatId, false);
      if (normalized.shouldPersist) trackChatForSave(chatId);
      return chat;
    }).finally(() => loadingChatsRef.current.delete(key));
    loadingChatsRef.current.set(key, loading);
    return loading;
  }

  // Compact, branch edits and model history consume every public message.
  // The operation owns this snapshot. It never enters chatsRef or the save baseline.
  async function readContextChat(chatId: string, signal?: AbortSignal): Promise<ChatThread | undefined> {
    const initial = await loadChatOwner(chatId);
    const entry = catalogRef.current.find(row => row.id === chatId);
    if (!initial || !entry || !chatOrdersRef.current[chatId]) return initial;
    const result = await fetchChatRecord(endpoint, chatId, entry.sourceProjectPath, { full: true, context: true, signal })
      .catch((cause: unknown) => {
        // Context reads carry the missing turn code in HTTP detail or the desktop envelope.
        if (cause instanceof ApiError && cause.status === 409 && !cause.code) {
          const code = chatStorageErrorCode(cause);
          if (code) throw new ApiError(cause.message, cause.status, cause.detail, code, cause.failureChannel);
        }
        throw cause;
      });
    const owner = getChatById(chatId);
    if (!owner || endpointRef.current !== endpoint || !chatRestoreMountedRef.current) return undefined;
    const full = normalizeStoredChatSnapshot(result.chats, [owner]).chats[0];
    if (!full || full.id !== chatId) return undefined;
    const base = chatBaselineFingerprintsRef.current[chatId];
    if (!base) return owner;
    return mergeContextChat(full, owner, base);
  }

  function markChatStorageConflict(conflictIds: string[]) {
    const conflictMarker: ChatRecoveryMarker = {
      storeId: "chat.concurrent-conflict",
      scope: "app",
      status: "conflict",
      reason: "concurrent_update",
      requiresApproval: false,
      invalidCount: conflictIds.length,
    };
    chatPersistenceBlockedRef.current = true;
    chatStorageConflictRef.current = true;
    setChatPersistenceBlocked(true);
    setChatRecoveries([conflictMarker]);
    setChatStorageError({ kind: "conflict", message: t("chat.sessionConcurrentConflict", { count: conflictIds.length }) });
  }

  function setChatSaveError(cause: unknown, fallback: string) {
    if (![...chatSaveFailuresRef.current.values()].some((failure) => failure.endpoint === endpoint && failure.cause === cause)) {
      unattributedChatSaveErrorRef.current = { endpoint, kind: "save", message: chatSaveErrorMessage(cause, fallback, t) };
      void reportChatStorageFailure(cause).catch(() => undefined);
    }
    refreshChatStorageError();
  }

  function refreshChatStorageError() {
    if (chatStorageConflictRef.current || chatPersistenceBlockedRef.current) return;
    const failures = [...chatSaveFailuresRef.current.values()].filter((failure) => failure.endpoint === endpoint);
    const failure = failures.length === 1 ? failures[0] : undefined;
    const unattributed = unattributedChatSaveErrorRef.current?.endpoint === endpoint
      ? unattributedChatSaveErrorRef.current
      : null;
    const next: ChatStorageError | null = failures.length
      ? {
          kind: "save",
          message: chatSaveErrorMessage(failure?.cause, t("chat.saveUnavailable"), t),
          ownerTitle: unattributed ? undefined : failure?.ownerTitle,
        }
      : unattributed;
    setChatStorageError((current) => current?.kind === next?.kind
      && current?.message === next?.message && current?.ownerTitle === next?.ownerTitle ? current : next);
  }

  function recordChatSaveFailure(chatId: string, version: number, cause: unknown, submitted?: PendingChatSave) {
    const ownerTitle = submitted
      ? submitted.snapshot[0]?.title?.trim() || catalogRef.current.find((entry) => entry.id === chatId)?.title?.trim() || t("sidebar.newChat")
      : undefined;
    chatSaveFailuresRef.current.set(chatId, { endpoint, version, cause, ownerTitle });
    void reportChatStorageFailure(cause).catch(() => undefined);
    trackChatForSave(chatId, version);
    refreshChatStorageError();
  }

  function completeChatSave(
    chatId: string,
    version: number,
    clearDirty: boolean,
    previousUnattributedError?: typeof unattributedChatSaveErrorRef.current,
  ) {
    const failure = chatSaveFailuresRef.current.get(chatId);
    const resolvedFailure = failure?.endpoint === endpoint && failure.version <= version
      && chatSaveFailuresRef.current.delete(chatId);
    const resolvedUnattributedError = previousUnattributedError?.endpoint === endpoint
      && unattributedChatSaveErrorRef.current === previousUnattributedError;
    if (resolvedUnattributedError) unattributedChatSaveErrorRef.current = null;
    if (resolvedFailure || resolvedUnattributedError) {
      refreshChatStorageError();
    }
    if (clearDirty && dirtyOwnersRef.current.get(chatId) === version) {
      dirtyOwnersRef.current.delete(chatId);
    }
  }

  function unchangedChatSaveFailure(chatId: string) {
    const failure = chatSaveFailuresRef.current.get(chatId);
    return failure?.endpoint === endpoint && failure.version === dirtyOwnersRef.current.get(chatId)
      && isStableChatSaveRejection(failure.cause) ? failure : undefined;
  }

  async function reconcileFetchedChatStorage(
    payload: LoadedChatStorageSnapshot,
    shouldCommit: () => boolean = () => true,
  ): Promise<ChatStorageLoadOutcome> {
    const localInputs = await readLocalChatInputs(endpoint).catch(() => []);
    if (!shouldCommit()) {
      return { status: "cancelled", chats: chatsRef.current, shouldPersist: false };
    }
    const sourceRevisions = sourceRevisionsFromPayload(payload.sources);
    // Missing and unmounted projects appear in sources for discovery only.
    // The backend's recoveries determine whether chat storage is writable.
    const recoveries = payload.recoveries || [];
    const blockingRecoveries = recoveries.filter((recovery) => recovery.status !== "recovered");
    const blocked = payload.writeBlocked === true || blockingRecoveries.length > 0;
    const recoveringFromDamagedSource = chatStorageRecoveryBlockedRef.current
      || recoveries.some((recovery) => recovery.status === "recovered");
    const { chats: unfilteredRemoteChats, interruptedCompactions } = normalizeStoredChatSnapshot(
      payload.chats,
      chatsLoadedRef.current ? chatsRef.current : [],
      true,
    );
    const unfilteredRemoteFingerprints = recoveringFromDamagedSource
      ? snapshotChatFingerprints(unfilteredRemoteChats, projectDurableChatFingerprint) : {};
    const remoteChats = recoveringFromDamagedSource
      ? unfilteredRemoteChats.filter((chat) => {
          if (!chatDeletedIdsRef.current.has(chat.id)) {
            return true;
          }
          const baselineFingerprint = chatBaselineFingerprintsRef.current[chat.id];
          return baselineFingerprint !== undefined && !chatStorageValuesEqual(unfilteredRemoteFingerprints[chat.id], baselineFingerprint);
        })
      : unfilteredRemoteChats;
    if (!shouldCommit()) {
      return { status: "cancelled", chats: chatsRef.current, shouldPersist: false };
    }
    const remoteDigests = chatDigestsFromPayload(payload.chatDigests, remoteChats);
    const remoteShapes = chatMetadataShapesFromPayload(payload.chatMetadataShapes, remoteChats);
    if (chatServerDigestsRef.current !== undefined && remoteDigests === undefined) {
      throw new Error("Chat storage response omitted chat version metadata after it was established.");
    }
    if ((chatServerDigestsRef.current !== undefined || remoteDigests !== undefined) && remoteShapes === undefined) {
      throw new Error("Chat storage response omitted chat metadata shape after it was established.");
    }
    chatSourceRevisionsRef.current = sourceRevisions;
    if (localInputs.length && !blocked) void acknowledgeLocalChatInputs(endpoint, remoteChats).catch(() => undefined);
    if (blocked) {
      const current = chatsRef.current;
      const currentIds = new Set(current.map((chat) => chat.id));
      const additions = remoteChats.filter(
        (chat) => !currentIds.has(chat.id) && chatBaselineFingerprintsRef.current[chat.id] === undefined,
      );
      const safeChats = restoreLocalChatInputs(additions.length ? [...current, ...additions] : current, localInputs, chatDeletedIdsRef.current);
      chatsRef.current = safeChats;
      setChats(safeChats);
      chatPersistenceBlockedRef.current = true;
      chatStorageRecoveryBlockedRef.current = true;
      setChatPersistenceBlocked(true);
      setChatRecoveries(recoveries);
      setChatStorageError({ kind: "blocked", message: t("chat.sessionRecoveryBlocked", { count: blockingRecoveries.length }) });
      return { status: "blocked", chats: safeChats, shouldPersist: false };
    }
    const reconciliationBaseline = recoveringFromDamagedSource
      ? {}
      : chatBaselineFingerprintsRef.current;
    let localChats = chatsRef.current;
    if (recoveringFromDamagedSource && localInputs.length) {
      // A blocked read may have shown the journal over a healthy transcript.
      // Undo that exact display overlay for reconciliation and restore it below.
      const projected = new Map(restoreLocalChatInputs(remoteChats, localInputs, chatDeletedIdsRef.current)
        .map((chat) => [chat.id, chat]));
      const remoteById = new Map(remoteChats.map((chat) => [chat.id, chat]));
      localChats = localChats.map((chat) => {
        const remote = remoteById.get(chat.id);
        const recovered = projected.get(chat.id);
        return remote && recovered !== remote && chatStorageValuesEqual(chat, recovered) ? remote : chat;
      });
    }
    const reconciled = reconcileChatStorage(
      reconciliationBaseline,
      localChats,
      remoteChats,
      projectDurableChatFingerprint,
      !recoveringFromDamagedSource && remoteDigests && chatServerDigestsRef.current
        ? { baseline: chatServerDigestsRef.current, remote: remoteDigests }
        : undefined,
    );
    if (reconciled.status === "conflict") {
      if (recoveringFromDamagedSource) {
        chatBaselineFingerprintsRef.current = {};
        chatServerDigestsRef.current = undefined;
        chatServerMetadataShapesRef.current = undefined;
      }
      chatStorageRecoveryBlockedRef.current = false;
      markChatStorageConflict(reconciled.conflictIds);
      return { status: "conflict", chats: chatsRef.current, shouldPersist: false };
    }
    const remoteFingerprints = reconciled.baselineFingerprints;
    Object.assign(chatOrdersRef.current, payload.itemOrders);
    const localById = new Map(localChats.map((chat) => [chat.id, chat]));
    const withLiveStreams = reconciled.chats.map((chat) => restoreLiveChatStreams(chat, localById.get(chat.id)));
    const restoredChats = restoreLocalChatInputs(withLiveStreams, localInputs, chatDeletedIdsRef.current);
    preserveInterruptedCompactionBaselines(remoteFingerprints, interruptedCompactions);
    const needsSave = restoredChats.filter((chat) => !chatStorageValuesEqual(projectDurableChatFingerprint(chat), remoteFingerprints[chat.id]));
    chatBaselineFingerprintsRef.current = remoteFingerprints;
    loadedChatSourcesRef.current = payload.loadedSources;
    chatServerDigestsRef.current = remoteDigests;
    chatServerMetadataShapesRef.current = remoteShapes;
    chatsRef.current = restoredChats;
    setChats(restoredChats);
    for (const chat of restoredChats) trimOwner(chat.id, visibleIdRef.current === chat.id);
    chatPersistenceBlockedRef.current = false;
    chatStorageRecoveryBlockedRef.current = false;
    chatStorageConflictRef.current = false;
    setChatPersistenceBlocked(false);
    setChatRecoveries(recoveries);
    // A merge can rediscover a dirty owner without making a new local edit.
    for (const chat of needsSave) trackChatForSave(chat.id);
    if (recoveringFromDamagedSource && !dirtyOwnersRef.current.size) refreshChatStorageError();
    return {
      status: "ready",
      chats: restoredChats,
      shouldPersist: needsSave.length > 0,
    };
  }

  // Prepare one immutable request at a time. Only the request and its prunable
  // ACK owner survive the network wait; the comparison inputs belong to this call.
  async function prepareChatSave(chatId: string, saveVersion: number): Promise<void> {
    const ownerChat = getChatById(chatId);
    const chat = ownerChat && filterPersistableChats([ownerChat])[0];
    if (!chat) return;
    const baseline = chatBaselineFingerprintsRef.current;
    const digests = chatServerDigestsRef.current ??= {};
    const shapes = chatServerMetadataShapesRef.current ??= {};
    const previous = baseline[chat.id];
    if (chatStorageValuesEqual(chat, previous)) return;
    const sourceRevisions = revisionsForSave(chat.id);
    const owner = catalogRef.current.find((entry) => entry.id === chat.id);
    const projectPath = owner?.sourceProjectPath ?? previous?.projectPath ?? chat.projectPath;
    const branch = branchWrites.current.get(chat.id);
    const acknowledgedOrder = chatOrdersRef.current[chat.id];
    let effectiveBaseline = previous;
    if (previous && acknowledgedOrder && !branch?.restoreBranch) {
      // A late delivery may update a row evicted after its previous ACK.
      // Compare only those known IDs against the same acknowledged revision.
      const localIds = new Set(previous.items.map(item => item.id));
      const missing = new Set(chat.items.filter(item => !localIds.has(item.id)).map(item => item.id));
      const ownerItems = acknowledgedOrder.filter(id => missing.has(id));
      if (ownerItems.length) {
        const response = await fetchChatRecord(endpoint, chat.id, projectPath, { owner: true, ownerItems });
        if (endpointRef.current !== endpoint || !chatRestoreMountedRef.current) return;
        if (response.chatDigests?.[chat.id] !== digests[chat.id])
          throw new ApiError("Chat changed while reloading a released row.", 409, { code: "chat_patch_base_changed" });
        const record = normalizeStoredChatSnapshot(response.chats, [], true).chats[0];
        const originals = record && filterPersistableChats([record])[0];
        const byId = new Map([...previous.items, ...(originals?.items.filter(item => missing.has(item.id)) ?? [])].map(item => [item.id, item]));
        effectiveBaseline = shareChatSnapshot(previous, { ...previous, items: acknowledgedOrder.flatMap(id => byId.get(id) ?? []) }) as ChatThread;
      }
    }
    const patch = buildChatStoragePatches([chat], { [chat.id]: effectiveBaseline }, digests, shapes, chatOrdersRef.current)?.[chat.id];
    if (branch && patch) {
      const known = new Set(chatOrdersRef.current[chat.id]);
      if (!branch.restoreBranch) patch.itemOrder = patch.itemOrder.filter(id => branch.prefix.has(id) || !known.has(id));
      else for (const id of Object.keys(patch.newItems)) {
        if (known.has(id)) delete patch.newItems[id]; // Pre-dispatch save failed; the old row is still on disk.
      }
    }
    const submitted = patch && effectiveBaseline
      ? buildChatStorageAcknowledgedBaseline(effectiveBaseline, chat, patch)
      : shareChatSnapshot(undefined, chat) as ChatThread;
    const request = { chatId: chat.id, projectPath, sourceRevisions,
      ...(branch ? { branchEditId: branch.branchEditId, restoreBranch: branch.restoreBranch } : {}),
      ...(patch ? { chatPatch: patch, displayPatch: true } : { chat: submitted }) };
    pendingChatSaveRef.current = { endpoint, snapshot: [submitted], chatId: chat.id, acknowledgedBaseline: submitted, saveVersion,
      itemOrder: patch?.itemOrder ?? chat.items.map(item => item.id),
      request, saveId: globalThis.crypto.randomUUID() };
  }

  async function prepareChatOwnerSave(chatId: string, saveVersion: number): Promise<void> {
    if (!chatDeletedIdsRef.current.has(chatId)) {
      await prepareChatSave(chatId, saveVersion);
      return;
    }
    const owner = catalogRef.current.find((entry) => entry.id === chatId);
    const projectPath = owner?.sourceProjectPath ?? chatBaselineFingerprintsRef.current[chatId]?.projectPath;
    if (projectPath === undefined) {
      return;
    }
    const request = { chatId, projectPath, sourceRevisions: revisionsForSave(chatId), delete: true as const };
    pendingChatSaveRef.current = { endpoint, snapshot: [], chatId, deleted: true, saveVersion,
      request, saveId: globalThis.crypto.randomUUID() };
  }

  async function settlePendingChatSave(clearDirty = true): Promise<void> {
    const pending = pendingChatSaveRef.current;
    if (!pending || pending.endpoint !== endpoint) return;
    const previousUnattributedError = unattributedChatSaveErrorRef.current;
    let result: ChatSaveReceipt;
    try {
      result = await saveChatRecord(pending.endpoint, pending.request, pending.saveId);
      if (result.ok !== true) throw new ApiError("Chat storage did not acknowledge the save.", 0);
    } catch (cause) {
      if (pendingChatSaveRef.current === pending && pending.endpoint === endpointRef.current) {
        if (!(cause instanceof ApiError) || cause.status !== 0) pendingChatSaveRef.current = null;
        if (!(cause instanceof ApiError) || cause.status !== 409) {
          recordChatSaveFailure(pending.chatId, pending.saveVersion, cause, pending);
        }
      }
      throw cause;
    }
    if (pendingChatSaveRef.current !== pending || endpointRef.current !== pending.endpoint || !chatRestoreMountedRef.current) return;
    pendingChatSaveRef.current = null;
    const { snapshot, chatId, deleted, request } = pending;
    const branch = branchWrites.current.get(chatId);
    if (branch && request.branchEditId === branch.branchEditId && request.restoreBranch === branch.restoreBranch) {
      branchWrites.current.delete(chatId);
    }
    delete loadedChatSourcesRef.current[chatId];
    const digests = chatServerDigestsRef.current ??= {};
    const shapes = chatServerMetadataShapesRef.current ??= {};
    const baseline = chatBaselineFingerprintsRef.current;
    if (result.sourceRevisions) mergeSourceRevisions(result.sourceRevisions);
    if (deleted) {
      delete baseline[chatId];
      delete chatOrdersRef.current[chatId];
      branchWrites.current.delete(chatId);
      delete digests[chatId];
      delete shapes[chatId];
      chatDeletedIdsRef.current.delete(chatId);
      catalogRef.current = catalogRef.current.filter((entry) => entry.id !== chatId);
      setCatalog(catalogRef.current);
      completeChatSave(chatId, pending.saveVersion, clearDirty, previousUnattributedError);
      return;
    }
    const savedDigests = chatDigestsFromPayload(result.chatDigests, snapshot);
    const savedShapes = chatMetadataShapesFromPayload(result.chatMetadataShapes, snapshot);
    if (savedDigests === undefined) {
      throw new Error("Chat storage acknowledgement omitted chat version metadata after it was established.");
    }
    if (savedShapes === undefined) {
      throw new Error("Chat storage acknowledgement omitted chat metadata shape after it was established.");
    }
    Object.assign(digests, savedDigests);
    Object.assign(shapes, savedShapes);
    if (pending.itemOrder) chatOrdersRef.current[chatId] = pending.itemOrder;
    const chat = snapshot[0];
    const acknowledged = pending.acknowledgedBaseline
      ?? snapshotChatFingerprints(snapshot, projectDurableChatFingerprint)[chatId] as ChatThread | undefined;
    const refs = result.chatRecoveryRefs?.[chatId];
    if (acknowledged) baseline[chatId] = refs
      ? shareChatSnapshot(acknowledged, projectAcknowledgedColdRecovery(acknowledged, undefined, refs)) as ChatThread
      : acknowledged;
    if (chat && refs) {
      const live = chatsRef.current.find(candidate => candidate.id === chatId);
      if (live) {
        const projected = projectAcknowledgedColdRecovery(live, chat, refs);
        if (live !== projected) {
          const next = chatsRef.current.map(candidate => candidate === live ? projected : candidate);
          chatsRef.current = next;
          setChats(next);
        }
      }
    }
    if (result.chatDisplayItems?.length && baseline[chatId]) {
      const replacements = new Map(result.chatDisplayItems.map(item => [item.id, normalizeAgentItemTimeline(item)]));
      const before = new Map(chat.items.map(item => [item.id, item]));
      const install = (target: ChatThread, guarded: boolean) => ({ ...target, items: target.items.map(item => {
        const replacement = replacements.get(item.id);
        if (!replacement) return item;
        const sent = before.get(item.id);
        return !guarded || sent && (chatStorageValuesEqual(sent, item)
          || chatStorageValuesEqual(withoutColdRecovery(sent), item)) ? replacement : item;
      }) });
      const prior = baseline[chatId]!;
      baseline[chatId] = shareChatSnapshot(prior, install(prior, false)) as ChatThread;
      chatsRef.current = chatsRef.current.map(row => row.id === chatId ? install(row, true) : row);
      setChats(chatsRef.current);
    }
    const owner = catalogRef.current.find((entry) => entry.id === chatId);
    const projectKey = normalizeProjectPathKey(chat.projectPath);
    const source = result.sourceRevisions?.find(row => row.scope === "project" && projectKey && normalizeProjectPathKey(row.projectPath) === projectKey)
      ?? result.sourceRevisions?.find(row => row.scope === "app");
    if (source) loadedChatSourcesRef.current[chatId] = source;
    if (source || owner) {
      const { id, sessionId, title, projectPath, projectType, pinned, archived, isTestChat, createdAt, updatedAt, lastViewedAt } = chat;
      const entry = { id, sessionId, title, projectPath, projectType, pinned, archived, isTestChat, createdAt, updatedAt, lastViewedAt,
        sourceProjectPath: source?.projectPath ?? (source ? "" : owner!.sourceProjectPath),
        sourceStoreId: source?.storeId ?? owner!.sourceStoreId };
      catalogRef.current = owner ? catalogRef.current.map(row => row === owner ? entry : row) : [...catalogRef.current, entry];
      setCatalog(catalogRef.current);
    }
    trimOwner(chatId, visibleIdRef.current === chatId);
    completeChatSave(chatId, pending.saveVersion, clearDirty, previousUnattributedError);
    void acknowledgeLocalChatInputs(endpoint, snapshot).catch(() => undefined);
  }

  async function settlePendingChatSaveBeforeRead(): Promise<void> {
    try {
      await settlePendingChatSave();
    } catch (cause) {
      // A definite conflict is handled by the authoritative read and merge.
      if (!(cause instanceof ApiError) || cause.status !== 409) throw cause;
    }
  }

  async function saveWithOneReconcileRetryWithinStorageOperation(
    chatIds: string[],
    clearDirty: boolean,
    retryRejected = false,
  ): Promise<void> {
    if (chatPersistenceBlockedRef.current) throw new Error(t("chat.sessionSaveBlocked"));
    let failure: unknown;
    const targetIds = new Set(chatIds);
    const pendingOwner = pendingChatSaveRef.current?.endpoint === endpoint ? pendingChatSaveRef.current.chatId : undefined;
    const owners = new Set(pendingOwner ? [pendingOwner, ...targetIds] : targetIds);
    for (const chatId of owners) {
      const rejection = unchangedChatSaveFailure(chatId);
      if (rejection && !retryRejected) {
        if (targetIds.has(chatId)) failure ??= rejection.cause;
        continue;
      }
      try {
        await saveChatOwnerWithReconcileRetry(chatId, clearDirty);
      } catch (cause) {
        if (targetIds.has(chatId)) failure ??= cause;
        // An uncertain write retains its exact request and still owns the queue.
        if (pendingChatSaveRef.current?.endpoint === endpoint || chatPersistenceBlockedRef.current) {
          throw failure ?? cause;
        }
      }
    }
    if (failure !== undefined) throw failure;
    refreshChatStorageError();
  }

  async function saveChatOwnerWithReconcileRetry(chatId: string, clearDirty: boolean): Promise<void> {
    for (let attempt = 0; attempt < 2; attempt += 1) {
      const version = dirtyOwnersRef.current.get(chatId) ?? chatsSaveVersionRef.current;
      let submitted = pendingChatSaveRef.current?.endpoint === endpoint ? pendingChatSaveRef.current : undefined;
      try {
        if (submitted) await settlePendingChatSave(clearDirty);
        await prepareChatOwnerSave(chatId, version);
        submitted = pendingChatSaveRef.current?.endpoint === endpoint ? pendingChatSaveRef.current : undefined;
        if (submitted) {
          await settlePendingChatSave(clearDirty);
        } else {
          const owner = getChatById(chatId);
          const baseline = chatBaselineFingerprintsRef.current[chatId];
          if (chatDeletedIdsRef.current.delete(chatId) || !chatSaveFailuresRef.current.has(chatId) || (owner && baseline
            && chatStorageValuesEqual(projectDurableChatFingerprint(owner), baseline))) {
            completeChatSave(chatId, version, clearDirty);
          } else {
            throw chatSaveFailuresRef.current.get(chatId)!.cause;
          }
        }
        return;
      } catch (cause) {
        const conflict = cause instanceof ApiError && cause.status === 409;
        if (attempt === 0 && conflict) {
          const payload = await fetchLoadedChatSnapshot(collectChatStorageProjectPaths(), undefined, chatId);
          const outcome = await reconcileFetchedChatStorage(payload);
          if (outcome.status === "ready") continue;
        }
        if (chatSaveFailuresRef.current.get(chatId)?.cause !== cause) {
          recordChatSaveFailure(chatId, submitted?.saveVersion ?? version, cause, submitted);
        }
        throw cause;
      }
    }
  }

  useEffect(() => {
    if (!runtimeConnected || !projectPrefsReady) {
      return;
    }
    const restoreProjectPaths = collectChatStorageProjectPaths();
    const restorePathKey = restoreProjectPaths.map((path) => normalizeProjectPathKey(path)).sort().join("\n");
    const restoreRequestKey = `${endpoint}\n${restorePathKey}`;
    if (chatsLoadedRef.current && restoredChatRequestKeyRef.current === restoreRequestKey) {
      return;
    }
    if (chatRestoreInFlightKeysRef.current.has(restoreRequestKey)) {
      chatRestoreIntentKeyRef.current = restoreRequestKey;
      restoredChatRequestKeyRef.current = restoreRequestKey;
      return;
    }
    chatRestoreIntentKeyRef.current = restoreRequestKey;
    chatRestoreInFlightKeysRef.current.add(restoreRequestKey);
    chatsLoadedRef.current = false;
    setChatStorageLoadSucceeded(false);
    setChatStorageReady(false);
    restoredChatRequestKeyRef.current = restoreRequestKey;
    const isCurrentRestore = () => (
      chatRestoreMountedRef.current && chatRestoreIntentKeyRef.current === restoreRequestKey
    );
    void (async () => {
      try {
        const outcome = await enqueueChatStorageOperation(async () => {
          if (!isCurrentRestore()) {
            return { status: "cancelled", chats: chatsRef.current, shouldPersist: false } satisfies ChatStorageLoadOutcome;
          }
          await settlePendingChatSaveBeforeRead();
          const payload = await fetchLoadedChatSnapshot(restoreProjectPaths, isCurrentRestore);
          return reconcileFetchedChatStorage(
            payload,
            () => isCurrentRestore(),
          );
        }, "restore");
        if (!isCurrentRestore() || outcome.status === "cancelled") {
          return;
        }
        chatsLoadedRef.current = true;
        setChatStorageLoadSucceeded(true);
        void Promise.allSettled(pendingChatIdsRef.current.map(loadChatOwner)).then(() => {
          if (isCurrentRestore()) setChatStorageReady(true);
        });
        if (outcome.chats.length > 0) {
          const initialSaveVersion = chatsSaveVersionRef.current;
          if (outcome.shouldPersist && !chatPersistenceBlockedRef.current) {
            if (chatTimestampCacheTimerRef.current) {
              window.clearTimeout(chatTimestampCacheTimerRef.current);
            }
            chatTimestampCacheTimerRef.current = window.setTimeout(() => {
              chatTimestampCacheTimerRef.current = null;
              if (chatsSaveVersionRef.current !== initialSaveVersion) {
                return;
              }
              void enqueueChatSave(false)
                .catch((cause) => setChatSaveError(cause, t("chat.saveUnavailable")));
            }, 3000);
          }
        }
      } catch {
        if (!isCurrentRestore()) {
          return;
        }
        chatsLoadedRef.current = false;
        restoredChatRequestKeyRef.current = "";
        setError(t("chat.sessionRestoreFailed"));
        // Durable follow-up recovery is independent from transcript fetch and
        // must still run when the chat snapshot endpoint is unavailable.
        setChatStorageReady(true);
      } finally {
        chatRestoreInFlightKeysRef.current.delete(restoreRequestKey);
      }
    })();
  }, [runtimeConnected, endpoint, projectPaths, customProjectPaths, projectPrefsReady, activeProjectPath, setError, t]);

  const reloadChatStorageState = useCallback(async (retryRejected = false): Promise<boolean> => {
    if (!runtimeConnected || !projectPrefsReady) {
      return false;
    }
    try {
      const reloaded = await enqueueChatStorageOperation(async () => {
        await settlePendingChatSaveBeforeRead();
        const payload = await fetchLoadedChatSnapshot(collectChatStorageProjectPaths());
        const outcome = await reconcileFetchedChatStorage(payload);
        if (outcome.status !== "ready") {
          return false;
        }
        if (dirtyOwnersRef.current.size) await saveWithOneReconcileRetryWithinStorageOperation(
          [...dirtyOwnersRef.current.keys()], true, retryRejected,
        );
        return true;
      }, "reload");
      if (reloaded) {
        if (retryRejected) unattributedChatSaveErrorRef.current = null;
        refreshChatStorageError();
      }
      return reloaded;
    } catch (cause) {
      setChatSaveError(cause, t("chat.saveUnavailable"));
      throw cause;
    }
  }, [activeProjectPath, customProjectPaths, endpoint, projectPaths, projectPrefsReady, runtimeConnected, t]);

  function retryChatStorage(): Promise<boolean> {
    if (chatStorageRetryRef.current) return chatStorageRetryRef.current;
    if (!runtimeConnected || !projectPrefsReady) {
      setChatStorageRetryUnavailable(true);
      return Promise.resolve(false);
    }
    setChatStorageRetryUnavailable(false);
    setRetryingChatStorage(true);
    const retry = reloadChatStorageState(true).finally(() => {
      chatStorageRetryRef.current = null;
      setRetryingChatStorage(false);
    });
    chatStorageRetryRef.current = retry;
    return retry;
  }

  const notifyChatStorageChanged = useChatStorageNotifications(endpoint, runtimeConnected, projectPrefsReady, reloadChatStorageState);

  const resolveChatStorageConflict = useCallback(async (): Promise<boolean> => {
    if (!runtimeConnected || !projectPrefsReady) {
      return false;
    }
    setResolvingChatStorageConflict(true);
    try {
      return await enqueueChatStorageOperation(async () => {
        const payload = await fetchLoadedChatSnapshot(collectChatStorageProjectPaths());
        if (payload.writeBlocked === true || (payload.recoveries || []).length > 0) {
          await reconcileFetchedChatStorage(payload);
          return false;
        }
        const sourceRevisions = sourceRevisionsFromPayload(payload.sources);
        const { chats: remoteChats } = normalizeStoredChatSnapshot(payload.chats);
        const remoteDigests = chatDigestsFromPayload(payload.chatDigests, remoteChats);
        const remoteShapes = chatMetadataShapesFromPayload(payload.chatMetadataShapes, remoteChats);
        if (chatServerDigestsRef.current !== undefined && remoteDigests === undefined) {
          throw new Error("Chat storage response omitted chat version metadata after it was established.");
        }
        if ((chatServerDigestsRef.current !== undefined || remoteDigests !== undefined) && remoteShapes === undefined) {
          throw new Error("Chat storage response omitted chat metadata shape after it was established.");
        }
        const localCopyIds = new Map<string, string>();
        const resolved = preserveConflictingChatCopies(
          chatBaselineFingerprintsRef.current,
          chatsRef.current,
          remoteChats,
          (chat, index) => {
            const suffix = globalThis.crypto?.randomUUID?.() || `${Date.now()}-${index}`;
            const id = `chat-recovered-${suffix}`;
            localCopyIds.set(chat.id, id);
            const now = new Date().toISOString();
            const copyLabel = t("chat.concurrentConflictLocalCopy");
            return {
              ...chat,
              id,
              sessionId: "",
              title: chat.title ? `${chat.title} — ${copyLabel}` : copyLabel,
              pinned: false,
              archived: false,
              revision: 0,
              createdAt: now,
              updatedAt: now,
            };
          },
          projectDurableChatFingerprint,
          chatServerDigestsRef.current && remoteDigests
            ? { baseline: chatServerDigestsRef.current, remote: remoteDigests }
            : undefined,
        );
        // The copy is a new durable chat, so materialize omitted history for
        // this explicit recovery operation only. An ordinary patch continues
        // to address just the sparse owner.
        for (const [sourceId, copyId] of localCopyIds) {
          const copyIndex = resolved.chats.findIndex(row => row.id === copyId);
          const full = await readContextChat(sourceId);
          if (full && copyIndex >= 0) resolved.chats[copyIndex] = { ...full, ...resolved.chats[copyIndex],
            items: full.items, attachmentPayloads: full.attachmentPayloads };
        }
        chatSourceRevisionsRef.current = sourceRevisions;
        Object.assign(chatOrdersRef.current, payload.itemOrders);
        chatBaselineFingerprintsRef.current = snapshotChatFingerprints(remoteChats, projectDurableChatFingerprint);
        loadedChatSourcesRef.current = payload.loadedSources;
        chatServerDigestsRef.current = remoteDigests;
        chatServerMetadataShapesRef.current = remoteShapes;
        chatsRef.current = resolved.chats;
        setChats(resolved.chats);
        onConflictCopies(localCopyIds);
        // Keep the visible recovery marker until the conflict-preserving CAS
        // write succeeds. Internally unblock only this serialized write.
        chatPersistenceBlockedRef.current = false;
        for (const chat of resolved.chats) trackChatForSave(chat.id);
        try {
          await saveWithOneReconcileRetryWithinStorageOperation(resolved.chats.map(chat => chat.id), true, true);
        } catch (cause) {
          chatPersistenceBlockedRef.current = true;
          setChatPersistenceBlocked(true);
          throw cause;
        }
        chatStorageRecoveryBlockedRef.current = false;
        setChatPersistenceBlocked(false);
        setChatRecoveries([]);
        chatStorageConflictRef.current = false;
        refreshChatStorageError();
        return true;
      }, "conflict-resolution");
    } finally {
      setResolvingChatStorageConflict(false);
    }
  }, [activeProjectPath, customProjectPaths, endpoint, projectPaths, projectPrefsReady, runtimeConnected, t]);

  useEffect(() => {
    if (!runtimeConnected) return;
    // A stream of renders must not postpone saving until the chat becomes idle.
    const timer = window.setInterval(() => {
      if (!chatsLoadedRef.current || chatPersistenceBlockedRef.current
        || ![...dirtyOwnersRef.current.keys()].some(chatId => !unchangedChatSaveFailure(chatId))) return;
      enqueueDebouncedChatSave();
    }, 800);
    return () => window.clearInterval(timer);
  }, [runtimeConnected, endpoint]);

  function trackChatForSave(chatId: string, version = chatsSaveVersionRef.current) {
    if (!dirtyOwnersRef.current.has(chatId)) dirtyOwnersRef.current.set(chatId, version);
  }

  function markChatsDirty(chatId: string) {
    dirtyOwnersRef.current.set(chatId, ++chatsSaveVersionRef.current);
  }

  /**
   * Whole-chat persistence is serialized so an older request can never finish
   * after (and overwrite) a newer snapshot. Callers that need a durable owner
   * or handoff boundary can await persistChatsNow instead of relying on the
   * normal debounce.
   */
  function enqueueChatSave(clearDirty: boolean, chatId?: string): Promise<void> {
    // A queued snapshot must never be paired with source revisions refreshed by
    // an earlier operation. Re-sample both the chat state and its generation
    // only when this operation reaches the head of the storage queue.
    return enqueueChatStorageOperation(() => saveWithOneReconcileRetryWithinStorageOperation(
      chatId ? [chatId] : [...dirtyOwnersRef.current.keys()], clearDirty,
    ), "save");
  }

  function persistChatsNow(chatId?: string): Promise<void> {
    return enqueueChatSave(true, chatId);
  }

  function reportChatSaveError(cause: unknown) {
    setChatSaveError(cause, t("chat.saveUnavailable"));
  }

  function enqueueDebouncedChatSave(): void {
    if (chatsAutosavePendingRef.current) {
      chatsAutosaveRerunRequestedRef.current = true;
      return;
    }
    chatsAutosaveRerunRequestedRef.current = false;
    const pending = enqueueChatSave(true);
    chatsAutosavePendingRef.current = pending;
    void pending.then(() => {
      finishAutosave(pending, true);
    }, (cause) => {
      setChatSaveError(cause, t("chat.saveUnavailable"));
      finishAutosave(pending, false);
    });
  }

  function finishAutosave(pending: Promise<void>, succeeded: boolean): void {
    if (chatsAutosavePendingRef.current !== pending) return;
    chatsAutosavePendingRef.current = null;
    const rerun = chatsAutosaveRerunRequestedRef.current;
    chatsAutosaveRerunRequestedRef.current = false;
    if (!succeeded || !rerun || !dirtyOwnersRef.current.size || !runtimeConnected || chatPersistenceBlockedRef.current) return;
    // Changes received during a slow save need one latest snapshot. Debounced
    // autosaves never accumulate one stale FIFO operation per render.
    queueMicrotask(() => enqueueDebouncedChatSave());
  }

  function touchChat(chat: ChatThread, timestamp = new Date().toISOString()): ChatThread {
    return { ...chat, createdAt: chat.createdAt || timestamp, updatedAt: timestamp };
  }

  function updateChat(chatId: string, updater: (chat: ChatThread) => ChatThread, released?: ConversationItem[]): boolean {
    return updateChatIfRevision(chatId, undefined, updater, released);
  }

  /**
   * Apply one chat mutation only when the caller still owns the observed
   * revision. Long-running work (context compaction, delivery materialization,
   * approvals) must use this instead of committing an old snapshot over a
   * newer chat.
   */
  function updateChatIfRevision(
    chatId: string,
    expectedRevision: number | undefined,
    updater: (chat: ChatThread) => ChatThread,
    released?: ConversationItem[],
  ): boolean {
    let changed = false;
    const next = chatsRef.current.map((chat) => {
      if (chat.id !== chatId) {
        return chat;
      }
      const baseline = chatBaselineFingerprintsRef.current[chatId];
      const order = chatOrdersRef.current[chatId];
      const pageChat = readDisplayedPage();
      const visible = pageChat?.id === chatId ? pageChat.items : [];
      const available = released?.length ? [...visible, ...released] : visible;
      const held = new Set([...chat.items, ...(baseline?.items ?? [])].map(item => item.id));
      const onPage = order && baseline && available.length
        ? new Map(available.filter(item => !held.has(item.id)).map(item => [item.id, item])) : undefined;
      const revisioned = applyRevisionedChatUpdate(chat, expectedRevision, (previous) => {
        const live = materializeLiveTurns(previous);
        if (!order || !baseline || !onPage?.size) {
          const next = updater(live);
          return next === live ? previous : next;
        }
        const lookup = new Map([...onPage, ...live.items.map(item => [item.id, item] as const)]);
        for (const item of onPage.values()) {
          if (!pageOriginals.current.has(item)) pageOriginals.current.set(item, snapshotChatValue(item) as ConversationItem);
        }
        const working = { ...live, items: completeChatItemOrder(order, baseline.items, live.items)
          .flatMap(id => lookup.get(id) ?? []) };
        const updated = updater(working);
        // Attach baselines only for displayed rows actually changed/removed.
        const after = new Map(updated.items.map(item => [item.id, item]));
        const changed = [...onPage.values()].map(item => pageOriginals.current.get(item)!)
          .filter(item => !chatStorageValuesEqual(after.get(item.id), item));
        if (updated === working && !changed.length) return previous;
        const changedIds = new Set(changed.map(item => item.id));
        if (changed.length) {
          const original = new Map([...baseline.items, ...changed].map(item => [item.id, item]));
          chatBaselineFingerprintsRef.current[chatId] = shareChatSnapshot(baseline, { ...baseline,
            items: order.flatMap(id => original.get(id) ?? []) }) as ChatThread;
        }
        return { ...updated, items: updated.items.filter(item => !onPage.has(item.id) || changedIds.has(item.id)) };
      });
      if (!revisioned.applied) {
        return chat;
      }
      const updated = revisioned.chat;
      const items = stripSupersededStreamingItems(updated.items);
      changed = true;
      const cached = cacheChatContextUsageFast({
        ...(items === updated.items ? updated : { ...updated, items }),
      });
      // An unloaded receipt can still describe this window, but never the one before a new handoff.
      const newBoundary = updated.compaction?.status === "applied"
        && (chat.compaction?.status !== "applied" || updated.compaction.generation !== chat.compaction.generation);
      return order && !newBoundary && !cached.contextUsageCache && updated.contextUsageCache
        ? { ...cached, contextUsageCache: updated.contextUsageCache } : cached;
    });
    if (!changed) {
      return false;
    }
    markChatsDirty(chatId);
    chatsRef.current = next;
    setChats(next);
    return true;
  }

  function appendToChat(chatId: string, item: ConversationItem) {
    updateChat(chatId, (chat) => touchChat({ ...chat, items: [...chat.items, item] }));
  }

  function makeDraftChat(id: string, projectPath: string, projectType: ProjectType, dirty = false) {
    const now = new Date().toISOString();
    const created: ChatThread = { id, sessionId: "", title: "", projectPath, projectType, createdAt: now, updatedAt: now, revision: 0, items: [] };
    chatsRef.current = [created, ...chatsRef.current];
    setChats(chatsRef.current);
    if (dirty) markChatsDirty(id);
    return created;
  }

  function getChatById(chatId: string) {
    return chatsRef.current.find((chat) => chat.id === chatId);
  }

  // A reconnect delivers multiple receipts together. Read their missing rows in one owner request.
  const releasedReads = useMemo(() => new Map<string, { ids: Set<string>; rows: Promise<ConversationItem[]> }>(), [endpoint]);
  function lookupReleasedChatItems(chatId: string, itemIds: string[]): Promise<ConversationItem[]> | undefined {
    const chat = getChatById(chatId);
    const order = chatOrdersRef.current[chatId];
    if (!chat || !order) return;
    const released = itemIds.filter(id => order.includes(id) && !chat.items.some(item => item.id === id));
    if (!released.length) return;
    let pending = releasedReads.get(chatId);
    if (!pending) {
      const ids = new Set<string>();
      const rows = Promise.resolve().then(async () => {
        releasedReads.delete(chatId);
        const owner = catalogRef.current.find(entry => entry.id === chatId);
        const record = await fetchChatRecord(endpoint, chatId, owner?.sourceProjectPath ?? chat.projectPath, { owner: true, ownerItems: [...ids] });
        if (endpointRef.current !== endpoint) return [];
        return normalizeStoredChatSnapshot(record.chats, [], true).chats[0]?.items ?? [];
      });
      pending = { ids, rows };
      releasedReads.set(chatId, pending);
    }
    for (const id of released) pending.ids.add(id);
    return pending.rows.then(rows => rows.filter(item => released.includes(item.id)));
  }

  async function readReleasedChatItems(chatId: string, itemIds: string[]): Promise<ConversationItem[]> {
    return lookupReleasedChatItems(chatId, itemIds) ?? [];
  }

  async function setProjectArchived(key: string, ids: string[], archived: boolean) {
    await Promise.all(ids.map(loadChatOwner));
    const next = chatsRef.current.map((chat) => {
      if (normalizeProjectPathKey(chat.projectPath) !== key || chat.archived === archived) return chat;
      markChatsDirty(chat.id);
      return { ...chat, archived };
    });
    chatsRef.current = next;
    setChats(next);
  }

  async function deleteChatPermanently(chatId: string) {
    const removedSnapshot = getChatById(chatId);
    const removedEntry = catalogRef.current.find((entry) => entry.id === chatId);
    const removed = removedSnapshot ?? removedEntry;
    if (!removed || chatDeletedIdsRef.current.has(chatId)) return;
    const removedIndex = chatsRef.current.findIndex((chat) => chat.id === chatId);
    chatDeletedIdsRef.current.add(chatId);
    markChatsDirty(chatId);
    const next = chatsRef.current.filter((chat) => chat.id !== chatId);
    chatsRef.current = next;
    setChats(next);
    onDelete(chatId);
    // The backend's runtime sessions are keyed by the session id echoed from
    // the agent run (chat.sessionId), not by the client chat id. A chat that
    // never ran has no runtime session and no native history to discard.
    const runtimeSessionId = (removed.sessionId || "").trim();
    const deleteSaveVersion = chatsSaveVersionRef.current;
    let durableDeletionCommitted = false;
    try {
      // The user explicitly deleted this conversation. Discard its pending
      // local inputs first so a crash after server deletion cannot recreate it.
      await removeLocalChatInputs(endpoint, chatId).catch(() => undefined);
      try {
        await persistChatsNow(chatId);
      } catch (cause) {
        if (chatDeletedIdsRef.current.has(chatId)) throw cause;
        reportChatSaveError(cause);
      }
      durableDeletionCommitted = true;
      forgetPage(chatId);
      removeChatFromSidebarCache(chatId);
      await removeChatTranscriptCache(endpoint, chatId, removed.projectPath);
      if (runtimeSessionId && ![...chatsRef.current, ...catalogRef.current].some((chat) => chat.sessionId.trim() === runtimeSessionId)) {
        const result = await deleteChatPermanentlyApi(endpoint, runtimeSessionId);
        if (result.ok !== true) throw new ApiError("Runtime cleanup did not return success.", 0);
      }
    } catch (cause: unknown) {
      const rollbackUnchangedSave = chatsSaveVersionRef.current === deleteSaveVersion;
      if (!durableDeletionCommitted) {
        chatDeletedIdsRef.current.delete(chatId);
        const restored = [...chatsRef.current];
        if (removedSnapshot && removedIndex >= 0 && !restored.some((chat) => chat.id === chatId)) {
          restored.splice(Math.min(removedIndex, restored.length), 0, removedSnapshot);
        }
        chatsRef.current = restored;
        setChats(restored);
        markChatsDirty(chatId);
        const failure = chatSaveFailuresRef.current.get(chatId);
        if (rollbackUnchangedSave && failure?.version === deleteSaveVersion) failure.version = chatsSaveVersionRef.current;
      }
      if (durableDeletionCommitted) {
        setError(t("chat.deletePermanentlyPartialSuccess"));
      } else {
        setChatSaveError(cause, t("chat.deletePermanentlyFailed"));
      }
    }
  }

  async function recycleProjectWithChats(path: string, recycle: () => Promise<ProjectRecycleResult>, unregisterOnly = false) {
    return enqueueChatStorageOperation(async () => {
      // The queue drains in-flight writes. For unregister, leave remaining
      // edits pending until the missing project's chats have been cleared.
      if (!unregisterOnly && dirtyOwnersRef.current.size) {
        await saveWithOneReconcileRetryWithinStorageOperation([...dirtyOwnersRef.current.keys()], true);
      } else if (!unregisterOnly) {
        await settlePendingChatSave();
      }
      const result = await recycle();
      const keys = new Set([path, result.path].map(normalizeProjectPathKey));
      const removed = (entry: { projectPath?: string; sourceProjectPath?: string }) =>
        keys.has(normalizeProjectPathKey(entry.projectPath))
        || keys.has(normalizeProjectPathKey(entry.sourceProjectPath));
      const ids = new Set([
        ...chatsRef.current.filter(removed).map((chat) => chat.id),
        ...catalogRef.current.filter(removed).map((chat) => chat.id),
        ...sidebarCacheEntries.filter(removed).map((chat) => chat.id),
      ]);
      for (const [id, baseline] of Object.entries(chatBaselineFingerprintsRef.current)) {
        if (baseline && removed(baseline)) ids.add(id);
      }
      for (const id of ids) {
        delete chatBaselineFingerprintsRef.current[id];
        delete chatOrdersRef.current[id];
        branchWrites.current.delete(id);
        forgetPage(id);
        if (chatServerDigestsRef.current) delete chatServerDigestsRef.current[id];
        if (chatServerMetadataShapesRef.current) delete chatServerMetadataShapesRef.current[id];
        chatDeletedIdsRef.current.delete(id);
        completeChatSave(id, dirtyOwnersRef.current.get(id) ?? chatsSaveVersionRef.current, true);
      }
      const keep = (entry: { id: string }) => !ids.has(entry.id);
      chatsRef.current = chatsRef.current.filter(keep);
      catalogRef.current = catalogRef.current.filter(keep);
      pendingChatIdsRef.current = pendingChatIdsRef.current.filter((id) => !ids.has(id));
      chatSourceRevisionsRef.current = chatSourceRevisionsRef.current.filter(
        (source) => !keys.has(normalizeProjectPathKey(source.projectPath)),
      );
      if (result.sourceRevisions) mergeSourceRevisions(result.sourceRevisions);
      const pending = pendingChatSaveRef.current;
      if (pending && (ids.has(pending.chatId) || pending.snapshot.some(removed))) {
        pendingChatSaveRef.current = null;
      }
      setChats(chatsRef.current);
      setCatalog((current) => current?.filter(keep) ?? null);
      setSidebarCacheEntries((current) => current.filter(keep));
      onRecycle(keys, ids);
      await Promise.allSettled([...ids].flatMap((id) => [
        removeLocalChatInputs(endpoint, id),
        removeChatTranscriptCache(endpoint, id, path),
      ]));
      return result;
    }, "recycle-project");
  }

  async function findPersistedChat(chatId: string) {
    let entry = catalogRef.current.find((candidate) => candidate.id === chatId);
    if (!entry) {
      await reloadChatStorageState();
      entry = catalogRef.current.find((candidate) => candidate.id === chatId);
    }
    return entry ? getChatById(chatId) ?? { ...entry, items: [] } : undefined;
  }

  return {
    chats, activeChat, activeOrder, catalog, sidebarCacheEntries, ownerVersion,
    deleted: chatDeletedIdsRef.current as ReadonlySet<string>, chatStorageLoadSucceeded,
    makeDraftChat, setProjectArchived, chatStorageReady, loadChatOwner,
    readContextChat,
    isStoredOwner: (chatId: string) => Boolean(chatOrdersRef.current[chatId]),
    markBranchWrite: (chatId: string, id: string, restore: boolean, prefix: Set<string>) =>
      branchWrites.current.set(chatId, { branchEditId: id, restoreBranch: restore, prefix }),
    chatRecoveries,
    chatPersistenceBlocked,
    chatStorageError,
    resolvingChatStorageConflict,
    resolveChatStorageConflict,
    reloadChatStorageState,
    retryChatStorage,
    retryingChatStorage,
    chatStorageRetryUnavailable,
    notifyChatStorageChanged,
    touchChat,
    updateChat,
    updateChatIfRevision,
    appendToChat,
    persistChatsNow,
    reportChatSaveError,
    getChatById,
    readReleasedChatItems, lookupReleasedChatItems,
    deleteChatPermanently, recycleProjectWithChats, findPersistedChat,
  };
}

function restoreLiveChatStreams(chat: ChatThread, local: ChatThread | undefined): ChatThread {
  if (!local || local === chat || local.sessionId !== chat.sessionId) return chat;
  const liveStreams = local.items.filter((item) => item.type === "streaming");
  if (!liveStreams.length) return chat;
  const items = [...chat.items];
  for (const stream of liveStreams) {
    if (items.some((item) => item.id === stream.id)) continue;
    // Keep a live response anchored to its preceding conversation item.
    // A foreground receipt may replace that anchor while an async run remains active.
    const anchor = local.items[local.items.indexOf(stream) - 1];
    const anchorIndex = anchor ? items.findIndex((item) => item.id === anchor.id) : -1;
    if (!anchor || anchorIndex >= 0) items.splice(anchorIndex + 1, 0, stream);
    else if (isExternalRuntimeStream(stream)) items.push(stream);
  }
  return { ...chat, items: stripSupersededStreamingItems(items) };
}

type LoadedChatStorageSnapshot = StoredChats<unknown> & {
  loadedSources: Record<string, ChatSourceRevision>;
  itemOrders?: Record<string, string[]>;
};

function useActiveOwnerOrder(chat: ChatThread | null, baseline: ChatThread | null, order?: string[]) {
  return useMemo(() => chat && baseline && order ? completeChatItemOrder(order, baseline.items, chat.items) : undefined,
    [chat, baseline, order]);
}
// The display page owns the one warm tail and its leave timer. The save owner
// releases its duplicate as soon as the user leaves, keeping only pending work.
function useReleaseInactiveOwner(
  endpoint: string, visibleId: string, trim: { current: (id: string, keepTail: boolean) => void },
) {
  useEffect(() => {
    if (visibleId) return () => trim.current(visibleId, false);
  }, [endpoint, visibleId, trim]);
}

function ownsRuntimeWork(item: ConversationItem) {
  return item.type === "user" && (Boolean(item.queueEnvelope && item.queueStatus
    && !["cancelled", "delivered"].includes(item.queueStatus)) || item.queuedFrom === true && !item.queueStatus)
    || item.type === "agent" && (item.response.status === "pending_approval" || item.response.status === "waiting_for_user");
}

function filterOwnerAttachments(chat: ChatThread): ChatThread {
  const hashes = new Set(chat.items.flatMap(item => item.type === "user" || item.type === "question_answer"
    ? (item.attachments ?? []).map(attachment => attachment.payloadHash) : []));
  const vault = Object.entries(chat.attachmentPayloads ?? {}).filter(([hash]) => hashes.has(hash));
  return { ...chat, attachmentPayloads: vault.length ? Object.fromEntries(vault) : undefined };
}

function preserveInterruptedCompactionBaselines(
  baselines: ChatStorageBaseline, migrations: ReadonlyMap<string, NonNullable<ChatThread["compaction"]>>,
) {
  for (const [id, compaction] of migrations) {
    const baseline = baselines[id];
    if (baseline) baselines[id] = { ...baseline, compaction };
  }
}
