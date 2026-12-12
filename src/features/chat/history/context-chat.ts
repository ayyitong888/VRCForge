import { completeChatItemOrder } from "../../../lib/chat-storage-delta";
import { chatStorageValuesEqual } from "../../../lib/chat-storage-reconcile";
import type { ChatThread } from "../../../lib/chat-types";

// Merge only local edits into the complete record. Display rows may omit tool results.
export function mergeContextChat(full: ChatThread, owner: ChatThread, base: ChatThread) {
  const local = new Map(owner.items.map(item => [item.id, item]));
  const stored = new Map(full.items.map(item => [item.id, item]));
  const before = new Map(base.items.map(item => [item.id, item]));
  const order = completeChatItemOrder(full.items.map(item => item.id), base.items, owner.items);
  const items = order.flatMap(id => {
    const changed = local.get(id);
    const serverItem = stored.get(id);
    const original = before.get(id);
    if (!changed || chatStorageValuesEqual(changed, original)) return serverItem ? [serverItem] : [];
    // A local approval/status edit must not replace the operation's full
    // timeline and public messages with the clipped card shown to its updater.
    if (changed.type === "agent" && original?.type === "agent" && serverItem?.type === "agent") {
      const response = { ...changed.response };
      if (chatStorageValuesEqual(response.steps, original.response.steps)) response.steps = serverItem.response.steps;
      if (chatStorageValuesEqual(response.attachments, original.response.attachments)) response.attachments = serverItem.response.attachments;
      if (response.plan && chatStorageValuesEqual(response.plan.publicMessages, original.response.plan?.publicMessages)) {
        response.plan = { ...response.plan, publicMessages: serverItem.response.plan?.publicMessages };
      }
      const timeline = chatStorageValuesEqual(changed.timeline, original.timeline) ? serverItem.timeline
        : mergeContextTimeline(serverItem.timeline ?? [], original.timeline ?? [], changed.timeline ?? []);
      return [{ ...changed, response, timeline }];
    }
    return [changed];
  });
  const view = { ...full, ...owner, items, attachmentPayloads: { ...full.attachmentPayloads, ...owner.attachmentPayloads } };
  return view;
}
function mergeContextTimeline<T extends { id: string }>(server: T[], before: T[], after: T[]) {
  const rows = new Map([...server, ...after].map(event => [event.id, event]));
  return completeChatItemOrder(server.map(event => event.id), before, after).flatMap(id => rows.get(id) ?? []);
}
