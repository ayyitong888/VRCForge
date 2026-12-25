import { compare, type Operation } from "fast-json-patch";
import { shareChatSnapshot, snapshotChatValue, type ChatStorageBaseline } from "./chat-storage-reconcile";
import type { ChatThread, ConversationItem } from "./chat-types";

export type ChatStoragePatch = {
  baseDigest: string;
  metadataPatch: Operation[];
  itemOrder: string[];
  itemPatches: Record<string, Operation[]>;
  newItems: Record<string, ConversationItem>;
};

export type ChatStoragePatches = Record<string, ChatStoragePatch>;
export type ChatMetadataShape = Record<string, unknown>;

/** Expand an actual edit of a sparse owner back into the acknowledged order.
 * IDs outside the owner's baseline were never offered to its updater. */
function dedupeOrderIds(ids: readonly string[]): string[] {
  const seen = new Set<string>();
  let hasDuplicate = false;
  for (const id of ids) {
    if (seen.has(id)) {
      hasDuplicate = true;
      break;
    }
    seen.add(id);
  }
  if (!hasDuplicate) return ids as string[];
  return Array.from(new Set(ids));
}

export function completeChatItemOrder(
  acknowledged: readonly string[], before: readonly { id: string }[], after: readonly { id: string }[],
): string[] {
  const dedupedAck = dedupeOrderIds(acknowledged);
  const dedupedAfter = deduplicateItems(after as readonly ConversationItem[], { source: "acknowledged" }, true).items;
  const owned = new Set(before.map(item => item.id));
  const retained = new Set(dedupedAfter.map(item => item.id));
  const hiddenBefore = new Map<string, string[]>();
  let hidden: string[] = [];
  let leadingHidden: string[] | undefined;
  let seenFirstRetained = false;
  for (const id of dedupedAck) {
    if (!owned.has(id) && !retained.has(id)) hidden.push(id);
    else if (retained.has(id)) {
      if (hidden.length) {
        if (!seenFirstRetained) leadingHidden = hidden;
        else hiddenBefore.set(id, hidden);
      }
      seenFirstRetained = true;
      hidden = [];
    }
  }
  const existing = new Set(dedupedAck);
  let lastExisting = dedupedAfter.length - 1;
  while (lastExisting >= 0 && !existing.has(dedupedAfter[lastExisting].id)) lastExisting--;
  const order: string[] = leadingHidden ? [...leadingHidden] : [];
  for (const [index, item] of dedupedAfter.entries()) {
    if (index === lastExisting + 1) order.push(...hidden);
    order.push(...(hiddenBefore.get(item.id) ?? []), item.id);
  }
  if (lastExisting + 1 === dedupedAfter.length) order.push(...hidden);
  return order;
}

const SHA256 = /^[a-f0-9]{64}$/;

/** Build the immutable ACK baseline from the submitted value and frozen prior state. */
export function buildChatStorageAcknowledgedBaseline(
  baseline: ChatThread,
  submitted: ChatThread,
  patch: ChatStoragePatch,
): ChatThread {
  const { items: _baselineItems, ...baselineMetadata } = baseline;
  const { items: submittedItems, ...submittedMetadata } = submitted;
  const baseItems = deduplicateItems(baseline.items, { chatId: baseline.id, source: "baseline" }, true).items;
  const subItems = deduplicateItems(submittedItems, { chatId: submitted.id, source: "current" }, true).items;
  const metadata = shareChatSnapshot(baselineMetadata, submittedMetadata) as Record<string, unknown>;
  const sameOrder = subItems.length === baseItems.length
    && subItems.every((item, index) => baseItems[index].id === item.id);
  if (sameOrder && !Object.keys(patch.itemPatches).length) {
    return metadata === baselineMetadata ? baseline : Object.freeze({ ...metadata, items: baseItems }) as ChatThread;
  }
  const byId = sameOrder ? undefined : new Map(baseItems.map(item => [item.id, item]));
  // buildChatStoragePatches derives itemOrder directly from this submitted array.
  const items = subItems.map((item, index) => {
    const previous = sameOrder ? baseItems[index] : byId?.get(item.id);
    if (!previous) return snapshotChatValue(item) as ConversationItem;
    return Object.prototype.hasOwnProperty.call(patch.itemPatches, item.id)
      ? shareChatSnapshot(previous, item) as ConversationItem : previous;
  });
  return Object.freeze({ ...metadata, items: Object.freeze(items) }) as ChatThread;
}

/**
 * Build raw-preserving deltas from the last accepted client projection.
 * Top-level item identity/order is carried separately so an array index patch
 * can never retarget another conversation item in the raw server record.
 */
export function buildChatStoragePatches(
  chats: ReadonlyArray<ChatThread>,
  baselineFingerprints: Readonly<ChatStorageBaseline>,
  serverDigests: Readonly<Record<string, string>> | undefined,
  serverShapes: Readonly<Record<string, ChatMetadataShape>> | undefined,
  acknowledgedOrders?: Readonly<Record<string, string[]>>,
): ChatStoragePatches | undefined {
  if (serverDigests === undefined) return undefined;
  if (serverShapes === undefined) {
    throw new Error("Chat storage returned no acknowledged metadata shape.");
  }
  const patches: ChatStoragePatches = {};
  for (const chat of chats) {
    const baseDigest = serverDigests[chat.id];
    if (baseDigest === undefined) continue;
    if (!SHA256.test(baseDigest)) {
      throw new Error("Chat storage returned an invalid acknowledged chat digest.");
    }
    const fingerprint = baselineFingerprints[chat.id];
    if (fingerprint === undefined) {
      throw new Error("Chat storage delta baseline is unavailable for an acknowledged chat.");
    }
    const baseline = fingerprint;
    if (!baseline || typeof baseline !== "object" || Array.isArray(baseline)) {
      throw new Error("Chat storage delta baseline is not a chat snapshot.");
    }
    if (baseline.id !== chat.id) {
      throw new Error("Chat storage delta baseline does not belong to the current chat.");
    }
    const shape = serverShapes[chat.id];
    if (!shape || typeof shape !== "object" || Array.isArray(shape)) {
      throw new Error("Chat storage delta shape is unavailable for an acknowledged chat.");
    }
    const order = acknowledgedOrders?.[chat.id];
    patches[chat.id] = buildChatStoragePatch(baseline, chat, baseDigest, shape, Boolean(order && order.length > baseline.items.length));
    if (order) patches[chat.id].itemOrder = completeChatItemOrder(order, baseline.items, chat.items);
  }
  return patches;
}

function buildChatStoragePatch(
  baseline: ChatThread,
  current: ChatThread,
  baseDigest: string,
  serverShape: ChatMetadataShape,
  partialOwner: boolean,
): ChatStoragePatch {
  const baselineItemsRaw = requireItems(baseline.items);
  const currentItemsRaw = requireItems(current.items);
  const { byId: baselineById } = deduplicateItems(baselineItemsRaw, { chatId: current.id, source: "baseline" });
  const { items: currentItems } = deduplicateItems(currentItemsRaw, { chatId: current.id, source: "current" });
  const baselineMetadata = projectMetadataToShape(withoutItems(baseline), serverShape);
  const currentMetadata = withoutItems(current);
  // A partial owner can add a vault entry even if its page did not contain
  // any attachments. Address the entry inside the existing server map.
  if (partialOwner && serverShape.attachmentPayloads) {
    baselineMetadata.attachmentPayloads ??= {};
    // A released item can share the last visible reference to this payload.
    currentMetadata.attachmentPayloads = {
      ...baselineMetadata.attachmentPayloads as object, ...currentMetadata.attachmentPayloads as object,
    };
  }
  const metadataPatch = compare(baselineMetadata, currentMetadata);
  // Old records can still carry the retired 85% lock in their raw metadata.
  if ("sessionReadOnly" in serverShape) metadataPatch.push({ op: "remove", path: "/sessionReadOnly" });
  assertAllowedOperations(metadataPatch, "metadata");

  const itemPatches: Record<string, Operation[]> = {};
  for (const item of currentItems) {
    const before = baselineById.get(item.id);
    if (!before || before === item) continue;
    const operations = compare(before, item);
    assertAllowedOperations(operations, "item");
    if (operations.length > 0) itemPatches[item.id] = operations;
  }

  return {
    baseDigest,
    metadataPatch,
    itemOrder: currentItems.map((item) => item.id),
    itemPatches,
    newItems: Object.fromEntries(
      currentItems
        .filter((item) => !baselineById.has(item.id))
        .map((item) => [item.id, structuredClone(item)]),
    ),
  };
}
/** Keep only fields known to exist in the server's value-free raw shape. */
function projectMetadataToShape(value: Record<string, unknown>, shape: ChatMetadataShape): Record<string, unknown> {
  const result: Record<string, unknown> = {};
  for (const [key, childShape] of Object.entries(shape)) {
    if (!Object.prototype.hasOwnProperty.call(value, key)) continue;
    const child = value[key];
    if (child && typeof child === "object" && !Array.isArray(child)
      && childShape && typeof childShape === "object" && !Array.isArray(childShape)) {
      result[key] = projectMetadataToShape(child as Record<string, unknown>, childShape as ChatMetadataShape);
    } else {
      result[key] = structuredClone(child);
    }
  }
  return result;
}

function withoutItems(chat: ChatThread): Record<string, unknown> {
  const { items: _items, ...metadata } = chat;
  return metadata;
}

function requireItems(value: unknown): ConversationItem[] {
  if (!Array.isArray(value)) throw new Error("Chat storage delta requires an items array.");
  return value as ConversationItem[];
}

function deduplicateItems(
  items: readonly ConversationItem[],
  context?: { chatId?: string; source: "baseline" | "current" | "acknowledged" },
  silent = false,
): { byId: Map<string, ConversationItem>; items: ConversationItem[]; duplicateIds: string[] } {
  const byId = new Map<string, ConversationItem>();
  const duplicateIds: string[] = [];
  for (const item of items) {
    if (!item || typeof item.id !== "string" || !item.id.trim()) {
      throw new Error("Chat storage delta requires unique stable item IDs.");
    }
    if (byId.has(item.id)) {
      duplicateIds.push(item.id);
    }
    byId.set(item.id, item);
  }
  if (duplicateIds.length > 0) {
    if (!silent) {
      console.warn("[chat-storage-delta] Deduplicated duplicate stable item IDs before building patch.", {
        chatId: context?.chatId ?? "",
        source: context?.source ?? "current",
        duplicateCount: duplicateIds.length,
        duplicateIds: Array.from(new Set(duplicateIds)),
      });
    }
    return { byId, items: Array.from(byId.values()), duplicateIds };
  }
  return { byId, items: items as ConversationItem[], duplicateIds };
}

function assertAllowedOperations(operations: Operation[], kind: "metadata" | "item"): void {
  for (const operation of operations) {
    const path = operation.path || "";
    const first = path.split("/")[1] || "";
    if (!path || first === "id" || (kind === "metadata" && first === "items")) {
      throw new Error(`Chat storage ${kind} patch contains a forbidden path.`);
    }
    if ("from" in operation) {
      const from = operation.from || "";
      const fromFirst = from.split("/")[1] || "";
      if (!from || fromFirst === "id" || (kind === "metadata" && fromFirst === "items")) {
        throw new Error(`Chat storage ${kind} patch contains a forbidden source path.`);
      }
    }
  }
}
