import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { fetchAgentTurnResponse, type AgentRuntimeRun } from "../lib/api";
import type { SubAgentTask } from "../lib/api/sub-agents";
import type { ChatAttachment, ChatThread } from "../lib/chat-types";
import { resolveAttachmentPayloadReferences } from "../lib/attachment-payloads";
import { agentRelaySource, displayedUserMessageText, isAgentRelayInput, replayInputIdentity } from "../lib/chat-relay-presentation";
import { normalizeSubAgentRoute, resolveAgentMode } from "../lib/agent-mode";
import { cloneChatAttachments, isRetryableConversationItem, latestConversationItemId, pendingConversationRetry } from "../lib/conversation-utils";
import type { QueuedTurn, RunSingleTurnOptions } from "../features/chat/turns/turn-types";
import type { useComposerDraft } from "./use-composer-draft";
import type { ProviderSnapshot } from "../features/providers/use-provider-settings";

type EditingMessageDraft = {
  chatId: string;
  itemId: string;
  withdrawnRelay?: Extract<ChatThread["items"][number], { type: "user" }>;
  draftText: string;
  draftAttachments: ChatAttachment[];
};

type EditOptions = Pick<ReturnType<typeof useComposerDraft>, "returnQueuedDraft"> & {
  endpoint: string;
  activeChatId: string;
  sending: boolean;
  compacting: boolean;
  hasQueue: boolean;
  runtimeRuns: readonly AgentRuntimeRun[];
  subAgentTasks: readonly SubAgentTask[];
  providerSnapshot: ProviderSnapshot;
  getChatById: (id: string) => ChatThread | undefined;
  readContextChat: (id: string) => Promise<ChatThread | undefined>;
  loadChatOwner: (id: string) => Promise<ChatThread | undefined>;
  isChatRunActive: (id: string) => boolean;
  hasUnresolvedRuntimeState: (id: string, sessionId: string) => boolean;
  editQueuedTurn: (turnId: string, chatId: string) => Promise<QueuedTurn | null>;
  runTurnNow: (chatId: string, turn: QueuedTurn, options?: RunSingleTurnOptions) => Promise<boolean>;
  validateMessageAttachmentCounts: (items: readonly ChatAttachment[]) => boolean;
  setRuntimeNotice: (notice: string) => void;
  setError: (message: string) => void;
  actionErrorMessage: (key: string, cause: unknown) => string;
};

export function useMessageEdit({
  endpoint, activeChatId, sending, compacting, hasQueue, runtimeRuns, subAgentTasks, providerSnapshot,
  getChatById, readContextChat, loadChatOwner, isChatRunActive, hasUnresolvedRuntimeState,
  editQueuedTurn, runTurnNow, validateMessageAttachmentCounts, returnQueuedDraft,
  setRuntimeNotice, setError, actionErrorMessage,
}: EditOptions) {
  const { t } = useTranslation();
  const [editingMessage, setEditingMessage] = useState<EditingMessageDraft | null>(null);
  const [savingMessageEdit, setSavingMessageEdit] = useState(false);
  const messageEditSaveInFlightRef = useRef(false);
  const messageEditSnapshotRef = useRef<{ draft: EditingMessageDraft | null; chatId: string; busy: boolean }>({ draft: null, chatId: "", busy: false });
  useEffect(() => {
    if (!editingMessage || editingMessage.chatId === activeChatId) {
      return;
    }
    setEditingMessage(null);
    setRuntimeNotice("");
  }, [activeChatId, editingMessage, setRuntimeNotice]);
  const retryState = { chatId: activeChatId, busy: sending || compacting || hasQueue, runs: runtimeRuns, tasks: subAgentTasks };
  const retryStateRef = useRef(retryState);
  retryStateRef.current = retryState;
  messageEditSnapshotRef.current = {
    draft: editingMessage,
    chatId: activeChatId,
    busy: isChatRunActive(activeChatId) || compacting || hasQueue
      || Boolean(editingMessage && hasUnresolvedRuntimeState(editingMessage.chatId, getChatById(editingMessage.chatId)?.sessionId || "")),
  };

  async function editConversationMessage(itemId: string) {
    const chat = await readContextChat(activeChatId).catch(() => undefined);
    if (!chat || messageEditSnapshotRef.current.chatId !== chat.id) {
      return;
    }
    if (latestConversationItemId(chat.items, (item) => item.type === "user") !== itemId) {
      setError(t("chat.latestMessageActionOnly", { defaultValue: "Only the latest message can be changed." }));
      return;
    }
    const item = chat.items.find((item) => item.id === itemId);
    if (!item || item.type !== "user") {
      return;
    }
    beginEdit(chat.id, item);
  }

  function beginEdit(chatId: string, item: NonNullable<EditingMessageDraft["withdrawnRelay"]>, withdrawn = false) {
    setEditingMessage({
      chatId, itemId: item.id,
      withdrawnRelay: withdrawn ? item : undefined,
      draftText: displayedUserMessageText(item),
      draftAttachments: cloneChatAttachments(item.attachments || []),
    });
    setRuntimeNotice(t("chat.editingMessage"));
  }

  async function editPendingConversationTurn(turnId: string) {
    const relayInput = isAgentRelayInput(turnId);
    const owner = getChatById(activeChatId) ?? (relayInput ? await loadChatOwner(activeChatId).catch(() => undefined) : undefined);
    const item = owner?.items.find((entry) => entry.type === "user" && entry.clientTurnId === turnId);
    if (relayInput || (item?.type === "user" && agentRelaySource(item) !== undefined)) {
      if (item?.type === "user" && await editQueuedTurn(turnId, activeChatId)
        && messageEditSnapshotRef.current.chatId === activeChatId) {
        beginEdit(activeChatId, { ...item, composerQueued: false, queueStatus: undefined,
          attachments: resolveAttachmentPayloadReferences(item.attachments || [], owner?.attachmentPayloads) }, true);
      }
      return;
    }
    const turn = await editQueuedTurn(turnId, activeChatId);
    if (!turn) return;
    returnQueuedDraft(activeChatId, {
      ...turn, attachments: resolveAttachmentPayloadReferences(turn.attachments, owner?.attachmentPayloads),
    }, true);
  }

  function cancelMessageEdit() {
    if (!editingMessage) {
      return;
    }
    setEditingMessage(null);
    setRuntimeNotice("");
  }

  function updateEditingMessageText(nextText: string) {
    setEditingMessage((current) => {
      if (!current) {
        return current;
      }
      return { ...current, draftText: nextText };
    });
  }

  function removeEditingMessageAttachment(attachmentId: string) {
    setEditingMessage((current) => {
      if (!current) {
        return current;
      }
      return {
        ...current,
        draftAttachments: current.draftAttachments.filter((attachment) => attachment.id !== attachmentId),
      };
    });
  }

  async function saveMessageEdit() {
    const draft = editingMessage;
    if (!draft || messageEditSaveInFlightRef.current) return false;
    if (messageEditSnapshotRef.current.busy || isChatRunActive(draft.chatId)) {
      setError(t("chat.cannotActionWhileRunning"));
      return true;
    }
    const nextText = draft.draftText.trim();
    const nextAttachments = cloneChatAttachments(draft.draftAttachments);
    if (!nextText && nextAttachments.length === 0) {
      cancelMessageEdit();
      return true;
    }
    if (!validateMessageAttachmentCounts(nextAttachments)) return true;
    messageEditSaveInFlightRef.current = true;
    setSavingMessageEdit(true);
    try {
      const originalChat = await readContextChat(draft.chatId);
      if (!originalChat || messageEditSnapshotRef.current.chatId !== originalChat.id
        || messageEditSnapshotRef.current.draft !== draft) return true;
      // Read the exact turn's live owner, not the ledger's historical tool and
      // approval events. "missing" also means no active/finalizing turn after
      // restart or recovery-cache expiry; it does not mean execution is pending.
      const revision = originalChat.revision;
      const originalItem = originalChat.items.find((item) => item.id === draft.itemId);
      const clientTurnId = originalItem?.type === "user" ? originalItem.clientTurnId : undefined;
      if (originalChat.sessionId && clientTurnId) {
        const state = await fetchAgentTurnResponse(endpoint, originalChat.sessionId, clientTurnId);
        if (!state.ok || state.sessionId !== originalChat.sessionId || state.clientTurnId !== clientTurnId
          || !["completed", "failed", "missing"].includes(state.status)) {
          setError(t("chat.cannotActionWhileRunning"));
          return true;
        }
      }
      const current = messageEditSnapshotRef.current;
      if (current.draft !== draft || current.chatId !== draft.chatId || current.busy || isChatRunActive(draft.chatId)) return true;
      const chat = await readContextChat(draft.chatId);
      const latest = messageEditSnapshotRef.current;
      if (!chat || chat.sessionId !== originalChat.sessionId || latest.draft !== draft
        || latest.chatId !== chat.id || latest.busy || isChatRunActive(chat.id)) return true;
      if (chat.revision !== revision) {
        setError(t("chat.editHistoryChanged"));
        return true;
      }
      const index = chat.items.findIndex((item) => item.id === draft.itemId);
      const item = draft.withdrawnRelay ?? chat.items[index];
      if (!item || item.type !== "user") return true;
      if (!draft.withdrawnRelay && latestConversationItemId(chat.items, (entry) => entry.type === "user") !== draft.itemId) {
        setError(t("chat.latestMessageActionOnly", { defaultValue: "Only the latest message can be changed." }));
        return true;
      }
      const replay = replayInputIdentity(item, "edit");
      const editAgentMode = resolveAgentMode(item.agentMode, item.planMode);
      const turn: QueuedTurn = {
        ...replay,
        text: replay.relayAttribution ? draft.draftText : nextText,
        agentMode: editAgentMode,
        subAgentRoute: normalizeSubAgentRoute(item.subAgentRoute),
        planMode: editAgentMode === "plan",
        unityCaptureRequested: item.unityCaptureRequested,
        attachments: nextAttachments,
        ...(editAgentMode === "orchestrator" && item.plannerRoute ? item.plannerRoute : providerSnapshot),
      };
      setEditingMessage(null);
      await runTurnNow(chat.id, turn, draft.withdrawnRelay ? undefined : replayBranch(chat, index));
    } catch (cause) {
      setError(actionErrorMessage("appActionError.editMessage", cause));
    } finally {
      messageEditSaveInFlightRef.current = false;
      setSavingMessageEdit(false);
    }
    return true;
  }

  function replayBranch(chat: ChatThread, index: number): RunSingleTurnOptions {
    return {
      baseItems: chat.items.slice(0, index),
      attachmentPayloads: chat.attachmentPayloads,
      compactedAttachmentRefs: chat.compactedAttachmentRefs,
      sessionId: chat.sessionId,
      restoreOnFailure: {
        items: chat.items.slice(index),
        sessionId: chat.sessionId,
        title: chat.title,
        updatedAt: chat.updatedAt,
      },
    };
  }

  async function retryConversationItem(itemId: string) {
    if (isChatRunActive(activeChatId) || retryStateRef.current.busy) {
      setError(t("chat.cannotActionWhileRunning"));
      return;
    }
    const chat = await readContextChat(activeChatId).catch(cause => {
      setError(actionErrorMessage("appActionError.editMessage", cause));
      return undefined;
    });
    const state = retryStateRef.current;
    if (!chat || state.chatId !== chat.id) return;
    if (state.busy || isChatRunActive(chat.id) || hasUnresolvedRuntimeState(chat.id, chat.sessionId)
      || pendingConversationRetry(chat, itemId, state.tasks, state.runs)) {
      setError(t("chat.cannotActionWhileRunning"));
      return;
    }
    const index = chat.items.findIndex((item) => item.id === itemId);
    if (index < 0) {
      return;
    }
    if (latestConversationItemId(chat.items, isRetryableConversationItem) !== itemId) {
      setError(t("chat.latestMessageActionOnly", { defaultValue: "Only the latest message can be changed." }));
      return;
    }
    let userIndex = chat.items[index].type === "user" ? index : -1;
    if (userIndex < 0) {
      for (let cursor = index - 1; cursor >= 0; cursor -= 1) {
        if (chat.items[cursor].type === "system_trigger") break;
        if (chat.items[cursor].type === "user") {
          userIndex = cursor;
          break;
        }
      }
    }
    const userItem = userIndex >= 0 ? chat.items[userIndex] : null;
    if (!userItem || userItem.type !== "user") {
      setError(t("chat.noPreviousUserMessage"));
      return;
    }
    const retryAgentMode = resolveAgentMode(userItem.agentMode, userItem.planMode);
    const turn: QueuedTurn = {
      ...replayInputIdentity(userItem, "retry"),
      text: displayedUserMessageText(userItem),
      agentMode: retryAgentMode,
      subAgentRoute: normalizeSubAgentRoute(userItem.subAgentRoute),
      planMode: retryAgentMode === "plan",
      unityCaptureRequested: userItem.unityCaptureRequested,
      attachments: cloneChatAttachments(userItem.attachments || []),
      ...(retryAgentMode === "orchestrator" && userItem.plannerRoute ? userItem.plannerRoute : providerSnapshot),
    };
    void runTurnNow(chat.id, turn, replayBranch(chat, userIndex));
  }

  return {
    editingMessage, editConversationMessage, editPendingConversationTurn, cancelMessageEdit,
    updateEditingMessageText, removeEditingMessageAttachment, saveMessageEdit, retryConversationItem,
    editSaveDisabledReason: editingMessage && (savingMessageEdit || sending || messageEditSnapshotRef.current.busy)
      ? t("chat.cannotActionWhileRunning") : "",
  };
}
