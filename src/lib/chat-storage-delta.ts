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
export function completeChatItemOrder(
  acknowledged: readonly string[], before: readonly { id: string }[], after: readonly { id: string }[],
): string[] {
  const owned = new Set(before.map(item => item.id));
  const retained = new Set(after.map(item => item.id));
  const hiddenBefore = new Map<string, string[]>();
  let hidden: string[] = [];
  for (const id of acknowledged) {
    if (!owned.has(id) && !retained.has(id)) hidden.push(id);
    else if (retained.has(id)) {
      if (hidden.length) hiddenBefore.set(id, hidden);
      hidden = [];
    }
  }
  const existing = new Set(acknowledged);
  let lastExisting = after.length - 1;
  while (lastExisting >= 0 && !existing.has(after[lastExisting].id)) lastExisting--;
  const order: string[] = [];
  for (const [index, item] of after.entries()) {
    if (index === lastExisting + 1) order.push(...hidden);
    order.push(...(hiddenBefore.get(item.id) ?? []), item.id);
  }
  if (lastExisting + 1 === after.length) order.push(...hidden);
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
  const metadata = shareChatSnapshot(baselineMetadata, submittedMetadata) as Record<string, unknown>;
  const sameOrder = submittedItems.length === baseline.items.length
    && submittedItems.every((item, index) => baseline.items[index].id === item.id);
  if (sameOrder && !Object.keys(patch.itemPatches).length) {
    return metadata === baselineMetadata ? baseline : Object.freeze({ ...metadata, items: baseline.items }) as ChatThread;
  }
  const byId = sameOrder ? undefined : new Map(baseline.items.map(item => [item.id, item]));
  // buildChatStoragePatches derives itemOrder directly from this submitted array.
  const items = submittedItems.map((item, index) => {
    const previous = sameOrder ? baseline.items[index] : byId?.get(item.id);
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
  const baselineItems = requireItems(baseline.items);
  const currentItems = requireItems(current.items);
  const baselineById = uniqueItems(baselineItems);
  uniqueItems(currentItems);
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

function uniqueItems(items: ConversationItem[]): Map<string, ConversationItem> {
  const result = new Map<string, ConversationItem>();
  for (const item of items) {
    if (!item || typeof item.id !== "string" || !item.id.trim() || result.has(item.id)) {
      throw new Error("Chat storage delta requires unique stable item IDs.");
    }
    result.set(item.id, item);
  }
  return result;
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
