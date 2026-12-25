import { useRef } from "react";
import { useTranslation } from "react-i18next";
import { acknowledgeSubAgentHandoff, fetchSubAgent, type SubAgentTask } from "../../lib/api";
import { subAgentLifecycleItems } from "../../lib/chat-timeline-presentation";
import { conversationItemStart } from "../../lib/chat-process-rounds";
import { chatStorageValuesEqual } from "../../lib/chat-storage-reconcile";
import type { ConversationItem } from "../../lib/chat-types";
import { isMergedAdopted, subAgentAdoptedHistoryItem } from "../../lib/subagent-merge";
import type { useChatSessions } from "../../hooks/use-chat-sessions";

type ParentHistory = Pick<ReturnType<typeof useChatSessions>,
  "getChatById" | "loadChatOwner" | "readReleasedChatItems" | "updateChat" | "touchChat" | "persistChatsNow">;

function insertIndexForSubAgentItem(items: readonly ConversationItem[], entry: ConversationItem): number {
  if (entry.type === "timeline_event" && entry.event.kind === "subagent") {
    const { clientTurnId, turnId } = entry.event;
    if (clientTurnId || turnId) {
      let parentIdx = -1;
      for (let i = items.length - 1; i >= 0; i -= 1) {
        const candidate = items[i];
        if (candidate.type === "agent") {
          const cid = candidate.response.clientTurnId;
          const tid = candidate.response.turnId || candidate.response.turn_id;
          if ((clientTurnId && cid === clientTurnId) || (turnId && tid === turnId)) {
            parentIdx = i;
            break;
          }
        } else if (candidate.type === "streaming") {
          if ((clientTurnId && candidate.clientTurnId === clientTurnId) || (turnId && candidate.turnId === turnId)) {
            parentIdx = i;
            break;
          }
        }
      }
      if (parentIdx >= 0) {
        let idx = parentIdx + 1;
        while (idx < items.length) {
          const next = items[idx];
          if (next.type === "timeline_event" && next.event.kind === "subagent"
            && ((clientTurnId && next.event.clientTurnId === clientTurnId) || (turnId && next.event.turnId === turnId))) {
            idx += 1;
            continue;
          }
          break;
        }
        return idx;
      }
    }
  }
  const entryTime = conversationItemStart(entry);
  if (!Number.isFinite(entryTime)) return items.length;
  for (let i = items.length - 1; i >= 0; i -= 1) {
    const existingTime = conversationItemStart(items[i]);
    if (Number.isFinite(existingTime) && existingTime <= entryTime) return i + 1;
  }
  return 0;
}

export function useSubAgentDelivery(endpoint: string, isCurrentEndpoint: (endpoint: string) => boolean, {
  getChatById, loadChatOwner, readReleasedChatItems, updateChat, touchChat, persistChatsNow,
}: ParentHistory) {
  const { t } = useTranslation();
  const busy = useRef(new Set<string>());
  const unsaved = useRef(new Set<string>());

  return async function reconcileSubAgentHandoffs(tasks: SubAgentTask[], onAcknowledged: (task: SubAgentTask) => void) {
    let retry: "owner" | "delivery" | undefined;
    for (const task of tasks) {
      if (!task.parentChatId) continue;
      if (busy.current.has(task.id)) {
        if (task.handoffStatus === "handoff_pending" || isMergedAdopted(task)) retry = "delivery";
        continue;
      }
      busy.current.add(task.id);
      try {
        const pending = task.handoffStatus === "handoff_pending";
        const parentChat = pending ? await loadChatOwner(task.parentChatId) : getChatById(task.parentChatId);
        if (!isCurrentEndpoint(endpoint)) return;
        if (!parentChat) {
          if (pending) retry ??= "owner";
          continue;
        }
        // Nested grandchildren belong to their parent worker's childSessionId, not the root chat timeline.
        if (task.parentSessionId && parentChat.sessionId && task.parentSessionId !== parentChat.sessionId) {
          continue;
        }
        const eventItems = subAgentLifecycleItems(task, t("agent.subagentTask"));
        const handoffId = `subagent-${task.id}`;
        const released = await readReleasedChatItems(parentChat.id, [...eventItems.map(item => item.id), handoffId]);
        if (!isCurrentEndpoint(endpoint) || !getChatById(parentChat.id)) continue;
        let adoptedItem = subAgentAdoptedHistoryItem(task);
        const existing = adoptedItem && (getChatById(parentChat.id)?.items.find(item => item.id === handoffId)
          ?? released.find(item => item.id === handoffId));
        if (adoptedItem && !task.result && !(existing?.type === "subagent" && isMergedAdopted(existing.task) && existing.task.result)) {
          const { task: detail } = await fetchSubAgent(endpoint, task.id);
          if (!isCurrentEndpoint(endpoint) || !getChatById(parentChat.id)) continue;
          if (detail.id !== task.id || detail.parentChatId !== parentChat.id || !isMergedAdopted(detail)
            || (task.resultAvailable && !detail.result && !detail.resultUnavailable)) {
            retry = "delivery";
            continue;
          }
          adoptedItem = subAgentAdoptedHistoryItem(detail);
        }
        const changed = updateChat(parentChat.id, (chat) => {
          const current = new Map([...released, ...chat.items].map(item => [item.id, item]));
          const updates: ConversationItem[] = [];
          let structureChanged = false;
          for (const item of eventItems) {
            const previous = current.get(item.id);
            if (!previous) {
              updates.push(item);
              structureChanged = true;
            } else if (previous.type === "timeline_event") {
              const payload = { ...previous.event.payload, ...item.event.payload };
              if (!chatStorageValuesEqual(payload, previous.event.payload)) {
                updates.push({ ...previous, event: { ...previous.event, payload } });
              }
            }
          }
          const handoff = current.get(handoffId);
          const handoffChanged = adoptedItem
            ? handoff?.type !== "subagent" || !isMergedAdopted(handoff.task) || (!handoff.task.result && Boolean(adoptedItem.task.result))
            : chat.items.some(item => item.id === handoffId);
          if (handoffChanged && adoptedItem) updates.push(adoptedItem);
          if (!updates.length && !handoffChanged) return chat;
          const replacements = new Map(updates.map(item => [item.id, item]));
          const items = chat.items.flatMap(item => {
            const update = replacements.get(item.id);
            if (update) {
              replacements.delete(item.id);
              return [update];
            }
            return handoffChanged && item.id === handoffId ? [] : [item];
          });
          if (replacements.size) {
            const added = [...replacements.values()].sort((left, right) => {
              const leftTime = conversationItemStart(left);
              const rightTime = conversationItemStart(right);
              return Number.isFinite(leftTime) && Number.isFinite(rightTime) ? leftTime - rightTime : 0;
            });
            for (const entry of added) {
              const targetIdx = insertIndexForSubAgentItem(items, entry);
              items.splice(targetIdx, 0, entry);
            }
          }
          const next = { ...chat, items };
          return structureChanged || handoffChanged ? touchChat(next, task.updatedAt || chat.updatedAt) : next;
        });
        if (changed) unsaved.current.add(task.id);
        if (pending || unsaved.current.has(task.id)) {
          await persistChatsNow(parentChat.id);
          unsaved.current.delete(task.id);
        }
        if (pending && isCurrentEndpoint(endpoint) && getChatById(parentChat.id)) {
          const acknowledged = await acknowledgeSubAgentHandoff(endpoint, task.id, task.revision);
          if (isCurrentEndpoint(endpoint)) onAcknowledged(acknowledged.task);
        }
      } catch {
        retry = "delivery";
      } finally {
        busy.current.delete(task.id);
      }
    }
    return retry;
  };
}
