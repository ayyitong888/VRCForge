import assert from "node:assert/strict";
import test from "node:test";
import { build } from "esbuild";

const { outputFiles } = await build({
  stdin: { resolveDir: process.cwd(), contents: `
    export { cacheChatContextUsageFast } from "./src/lib/chat-thread";
  ` },
  bundle: true, write: false, format: "esm",
});
const { cacheChatContextUsageFast } = await import(`data:text/javascript;base64,${Buffer.from(outputFiles[0].contents).toString("base64")}`);

test("context usage cache does not revive a pre-compaction receipt", () => {
  const usage = { exact: true, inputTokens: 9500, totalTokens: 9500 };
  const chat = {
    id: "chat-1",
    contextUsageCache: usage,
    items: [
      { id: "compact-1", type: "compact", text: "compressed", createdAt: "2026-10-14T02:24:00.000Z", contextUsageBoundaryItemId: "retained-agent", summarizedItemIds: [] },
      { id: "retained-agent", type: "agent", createdAt: "2026-10-14T02:23:59.000Z", response: { contextUsage: usage } },
    ],
  };
  const cached = cacheChatContextUsageFast(chat);
  assert.equal(cached.contextUsageCache, undefined);
  assert.deepEqual(cached.items[1].response.contextUsage, usage);
});

test("a post-compaction receipt becomes the derived cache", () => {
  const oldUsage = { exact: true, inputTokens: 9500, totalTokens: 9500 };
  const newUsage = { exact: true, inputTokens: 1200, totalTokens: 1200 };
  const chat = {
    id: "chat-1",
    contextUsageCache: oldUsage,
    items: [
      { id: "compact-1", type: "compact", text: "compressed", createdAt: "2026-10-14T02:24:00.000Z", contextUsageBoundaryItemId: "retained-agent", summarizedItemIds: [] },
      { id: "retained-agent", type: "agent", createdAt: "2026-10-14T02:23:59.000Z", response: { contextUsage: oldUsage } },
      { id: "new-agent", type: "agent", createdAt: "2026-10-14T02:24:01.000Z", response: { contextUsage: newUsage } },
    ],
  };
  assert.deepEqual(cacheChatContextUsageFast(chat).contextUsageCache, newUsage);
});

test("explicit boundary ids permit a timestamp-free post-compaction cache receipt", () => {
  const usage = { exact: true, inputTokens: 9500, totalTokens: 9500 };
  const chat = {
    id: "chat-1",
    contextUsageCache: usage,
    items: [
      { id: "compact-1", type: "compact", text: "compressed", createdAt: "2026-10-14T02:24:00.000Z", contextUsageBoundaryItemId: "retained-agent", summarizedItemIds: [] },
      { id: "retained-agent", type: "agent", response: { contextUsage: usage } },
      { id: "new-agent", type: "agent", response: { contextUsage: usage } },
    ],
  };
  assert.deepEqual(cacheChatContextUsageFast(chat).contextUsageCache, usage);
});
