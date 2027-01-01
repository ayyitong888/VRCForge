import { useReducer, useRef } from "react";
import { useTranslation } from "react-i18next";
import type { ChatAttachment } from "../lib/chat-types";
import { ingestChatAttachment } from "../lib/attachment-ingest";
import { MAX_FILES_PER_MESSAGE, MAX_QUOTES_PER_MESSAGE, messageAttachmentCounts, selectedTextAttachment } from "../lib/conversation-utils";
import type { useComposerDraft } from "./use-composer-draft";

type AttachmentOptions = Pick<ReturnType<typeof useComposerDraft>, "scope" | "setAttachments" | "reserveAttachmentAppend"> & {
  endpoint: string;
  developerOptionsEnabled: boolean;
  activeChatId: string;
  replySessionId?: string;
  ensureActiveChat: () => string;
  readComposerAttachments: () => ChatAttachment[];
  cancelPrediction: () => void;
  showTransientFailure: (kind: "upload", message: string) => void;
  actionErrorMessage: (key: string, cause: unknown) => string;
};

export function useComposerAttachments({
  scope, setAttachments, reserveAttachmentAppend, endpoint, developerOptionsEnabled,
  activeChatId, replySessionId, ensureActiveChat, readComposerAttachments, cancelPrediction,
  showTransientFailure, actionErrorMessage,
}: AttachmentOptions) {
  const { t } = useTranslation();
  const pending = useRef(new Map<string, number>());
  const [, refresh] = useReducer((n: number) => n + 1, 0);
  const pendingCount = () => pending.current.get(scope) ?? 0;
  const hasPendingFiles = () => pendingCount() > 0;
  function changePending(delta: number) {
    const count = pendingCount() + delta;
    if (count) pending.current.set(scope, count);
    else pending.current.delete(scope);
    refresh();
  }

  function validateMessageAttachmentCounts(items: readonly ChatAttachment[]) {
    const counts = messageAttachmentCounts(items);
    if (counts.files <= MAX_FILES_PER_MESSAGE && counts.quotes <= MAX_QUOTES_PER_MESSAGE) return true;
    showTransientFailure("upload", t("attachments.messageLimits", {
      files: MAX_FILES_PER_MESSAGE,
      quotes: MAX_QUOTES_PER_MESSAGE,
    }));
    return false;
  }

  async function addComposerFiles(files: FileList | File[] | null) {
    if (!files || files.length === 0) {
      return;
    }
    cancelPrediction();
    const composerAttachments = readComposerAttachments();
    const remaining = Math.max(0, MAX_FILES_PER_MESSAGE - messageAttachmentCounts(composerAttachments).files - pendingCount());
    if (remaining === 0) {
      const message = t("attachments.limitReached", { max: MAX_FILES_PER_MESSAGE });
      showTransientFailure("upload", message);
      return;
    }
    // Resetting the file input clears its live FileList while attachments are read.
    const overLimit = files.length > remaining;
    const selected = Array.from(files).slice(0, remaining);
    const chatId = replySessionId || activeChatId || ensureActiveChat();
    const nextAttachments: ChatAttachment[] = [];
    const appendAttachments = reserveAttachmentAppend();
    changePending(selected.length);
    try {
      for (const file of selected) {
        try {
          const attachment = await ingestChatAttachment(file, { endpoint, chatId, developerOptionsEnabled }, t);
          nextAttachments.push(attachment);
        } catch (cause) {
          showTransientFailure("upload", actionErrorMessage("attachments.readFileFailed", cause));
        }
      }
      appendAttachments((current) => {
        const available = Math.max(0, MAX_FILES_PER_MESSAGE - messageAttachmentCounts(current).files);
        return nextAttachments.slice(0, available);
      });
    } finally {
      changePending(-selected.length);
    }
    if (overLimit) {
      const message = t("attachments.limitOneTurn", { max: MAX_FILES_PER_MESSAGE });
      showTransientFailure("upload", message);
    }
  }

  function removeAttachment(id: string) {
    setAttachments((current) => current.filter((attachment) => attachment.id !== id));
  }

  function addQuote(text: string) {
    if (messageAttachmentCounts(readComposerAttachments()).quotes >= MAX_QUOTES_PER_MESSAGE) {
      showTransientFailure("upload", t("attachments.quoteLimitReached", { max: MAX_QUOTES_PER_MESSAGE }));
    } else {
      const quote = selectedTextAttachment(text);
      reserveAttachmentAppend()((current) => messageAttachmentCounts(current).quotes < MAX_QUOTES_PER_MESSAGE
        ? [quote]
        : []);
    }
  }

  return { addComposerFiles, removeAttachment, addQuote, hasPendingFiles, validateMessageAttachmentCounts };
}
