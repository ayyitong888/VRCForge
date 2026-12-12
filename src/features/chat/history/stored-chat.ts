import { normalizeSubAgentRoute, resolveAgentMode } from "../../../lib/agent-mode";
import { normalizeAttachmentPayloadVault, normalizeCompactedAttachmentReferences } from "../../../lib/attachment-payloads";
import { normalizeChatRevision, normalizeRestoredCompaction, restoredCompactionRequiresPersistence } from "../../../lib/chat-compaction-state";
import { normalizeGoalTriggerItems } from "../../../lib/chat-relay-presentation";
import {
  cacheChatContextUsageFast,
  cacheChatTimestampsFast,
  isStoredChat,
  normalizeAgentItemTimeline,
  normalizeChatContextUsage,
  stripTransientConversationItems,
} from "../../../lib/chat-thread";
import type { ChatThread } from "../../../lib/chat-types";

export function normalizeStoredChatSnapshot(values: unknown[], liveChats: ChatThread[] = [], partial = false) {
  const interruptedCompactions = new Map<string, NonNullable<ChatThread["compaction"]>>();
  const liveCompactions = new Map(liveChats.map((chat) => [chat.id, chat.compaction]));
  const chats = values.filter(isStoredChat).map((chat) => {
    // Storage notifications also read snapshots written by this live window.
    // Only cold restoration may classify its own active generation as abandoned;
    // the normal three-way merge still checks remote edits and revisions.
    const liveCompaction = liveCompactions.get(chat.id);
    const preserveActive = Boolean(liveCompaction?.generation
      && liveCompaction.generation === chat.compaction?.generation
      && liveCompaction.status === chat.compaction?.status
      && restoredCompactionRequiresPersistence(liveCompaction));
    const restoredCompactionWasInterrupted = !preserveActive && restoredCompactionRequiresPersistence(chat.compaction);
    const normalized: ChatThread = {
      id: chat.id,
      sessionId: typeof chat.sessionId === "string" ? chat.sessionId : "",
      title: typeof chat.title === "string" ? chat.title : "",
      titleSource: chat.titleSource === "auto" || chat.titleSource === "manual" ? chat.titleSource : undefined,
      isTestChat: chat.isTestChat === true ? true : undefined,
      projectPath: typeof chat.projectPath === "string" ? chat.projectPath : "",
      projectType: chat.projectType === "general" || chat.projectType === "unity"
        ? chat.projectType
        : (typeof chat.projectPath === "string" && chat.projectPath.trim() ? "unity" : "general"),
      createdAt: typeof chat.createdAt === "string" ? chat.createdAt : "",
      updatedAt: typeof chat.updatedAt === "string" ? chat.updatedAt : "",
      agentName: typeof chat.agentName === "string" ? chat.agentName : "",
      agentMode: resolveAgentMode(chat.agentMode, chat.planMode),
      subAgentRoute: normalizeSubAgentRoute(chat.subAgentRoute),
      planMode: chat.planMode === true,
      pinned: chat.pinned === true,
      archived: chat.archived === true,
      forkedFromChatId: typeof chat.forkedFromChatId === "string" ? chat.forkedFromChatId : undefined,
      forkSourceTitle: typeof chat.forkSourceTitle === "string" ? chat.forkSourceTitle : undefined,
      forkPointMessageId: typeof chat.forkPointMessageId === "string" ? chat.forkPointMessageId : undefined,
      forkPointSeq: Number.isInteger(chat.forkPointSeq) ? chat.forkPointSeq : undefined,
      forkInheritedItemCount: Number.isInteger(chat.forkInheritedItemCount) ? chat.forkInheritedItemCount : undefined,
      forkCheckpointId: typeof chat.forkCheckpointId === "string" ? chat.forkCheckpointId : undefined,
      forkDraft: typeof chat.forkDraft === "string" ? chat.forkDraft : undefined,
      revision: normalizeChatRevision(chat.revision),
      lastViewedAt: typeof chat.lastViewedAt === "string" ? chat.lastViewedAt : undefined,
      compaction: normalizeRestoredCompaction(chat.compaction, undefined, preserveActive),
      contextUsageCache: normalizeChatContextUsage(chat.contextUsageCache),
      attachmentPayloads: normalizeAttachmentPayloadVault(chat.attachmentPayloads),
      compactedAttachmentRefs: normalizeCompactedAttachmentReferences(chat.compactedAttachmentRefs),
      compactionRecoveryRefs: Array.isArray(chat.compactionRecoveryRefs)
        ? chat.compactionRecoveryRefs.filter((ref): ref is NonNullable<ChatThread["compactionRecoveryRefs"]>[number] => (
          Boolean(ref) && typeof ref === "object" && typeof ref.digest === "string"
          && typeof ref.chatId === "string" && typeof ref.itemId === "string"
        ))
        : undefined,
      items: normalizeGoalTriggerItems(stripTransientConversationItems(chat.items)).map(normalizeAgentItemTimeline),
    };
    // Missing display defaults, legacy timestamps and equivalent empty
    // attachment containers are presentation details of a read. An
    // interrupted durable compaction does require a recovery transition.
    if (restoredCompactionWasInterrupted && chat.compaction) interruptedCompactions.set(chat.id, chat.compaction);
    const timed = cacheChatTimestampsFast(normalized);
    return partial && timed.contextUsageCache ? timed : cacheChatContextUsageFast(timed);
  });
  return { chats, interruptedCompactions, shouldPersist: interruptedCompactions.size > 0 };
}
