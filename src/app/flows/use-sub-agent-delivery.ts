import { useRef } from "react";
import { useTranslation } from "react-i18next";
import { acknowledgeSubAgentHandoff, fetchSubAgent, type SubAgentTask } from "../../lib/api";
import { subAgentLifecycleItems } from "../../lib/chat-timeline-presentation";
import { chatStorageValuesEqual } from "../../lib/chat-storage-reconcile";
import type { ConversationItem } from "../../lib/chat-types";
import { isMergedAdopted, subAgentAdoptedHistoryItem } from "../../lib/subagent-merge";
import type { useChatSessions } from "../../hooks/use-chat-sessions";

type ParentHistory = Pick<ReturnType<typeof useChatSessions>,
  "getChatById" | "loadChatOwner" | "readReleasedChatItems" | "updateChat" | "touchChat" | "persistChatsNow">;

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
            items.push(...replacements.values());
            items.sort((left, right) => {
              const leftCreatedAt = "createdAt" in left ? left.createdAt : left.type === "subagent" ? left.task.mergedAt || left.task.updatedAt : "";
              const rightCreatedAt = "createdAt" in right ? right.createdAt : right.type === "subagent" ? right.task.mergedAt || right.task.updatedAt : "";
              const leftTime = Date.parse(leftCreatedAt || "");
              const rightTime = Date.parse(rightCreatedAt || "");
              return Number.isFinite(leftTime) && Number.isFinite(rightTime) ? leftTime - rightTime : 0;
            });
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
