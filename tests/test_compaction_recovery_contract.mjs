import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import ts from "typescript";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const source = await readFile(path.join(root, "src/lib/context-compaction.ts"), "utf8");
const start = source.indexOf("export function normalizeCompactionRecovery");
const end = source.indexOf("export const CONTEXT_COMPACTION_PREFIRE_RATIO");
const compiled = ts.transpileModule(source.slice(start, end), {
  compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 },
}).outputText;
const moduleUrl = `data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`;
const { normalizeCompactionRecovery, mergeCompactionRecovery } = await import(moduleUrl);

const first = {
  schema: "vrcforge.context_compaction_recovery.v1",
  sourceEntries: [{ role: "user", text: "tail" }],
  sourceDigest: "source-a",
  summary: "one",
  summaryDigest: "summary-a",
};

test("recovery deduplicates by source, summary, and summary source", () => {
  assert.deepEqual(normalizeCompactionRecovery(first), [first]);
  assert.deepEqual(normalizeCompactionRecovery([first]), [first]);
  assert.deepEqual(mergeCompactionRecovery(first, [first, { ...first, summaryDigest: "summary-b" }]), [
    first,
    { ...first, summaryDigest: "summary-b" },
  ]);
  const provider = { ...first, summarySource: "provider" };
  const fallback = { ...first, summarySource: "fallback" };
  assert.deepEqual(mergeCompactionRecovery(first, provider, fallback, first, { ...fallback }), [
    first, provider, fallback,
  ]);
});

test("malformed recovery is rejected without entering the model payload", () => {
  assert.deepEqual(normalizeCompactionRecovery({ sourceDigest: "bad", sourceEntries: [{ role: "user" }] }), []);
});

const conversation = await readFile(path.join(root, "src/lib/conversation-utils.ts"), "utf8");
const requestSource = await readFile(path.join(root, "src/features/chat/turns/prepare-turn-request.ts"), "utf8");
const runController = await readFile(path.join(root, "src/features/chat/turns/turn-receipt.ts"), "utf8");
const contextController = await readFile(path.join(root, "src/features/chat/turns/use-context-compaction-controller.ts"), "utf8");
test("ordinary chat history remains separate from recovery collection", () => {
  assert.match(conversation, /export function collectCompactionRecovery/);
  const historyBody = conversation.slice(conversation.indexOf("export function buildChatHistory"), conversation.indexOf("/** Recovery is sent"));
  assert.doesNotMatch(historyBody, /compactionRecovery/);
});

test("runtime replacement merges durable archives before projecting old items", () => {
  const compactStart = runController.indexOf('const compactItem: Extract<ConversationItem, { type: "compact" }>');
  const projectionStart = runController.indexOf("const projection = projectRuntimeCompactionItems", compactStart);
  const replacement = runController.slice(compactStart, projectionStart);
  assert.match(replacement, /mergeCompactionRecovery\(\s*collectCompactionRecovery\(sourceItems\),\s*responseRecovery/s);
  assert.match(requestSource, /item\.type === "question_answer"/);
  const replacementSource = contextController.slice(
    contextController.indexOf("function buildReplacementItems"),
    contextController.indexOf("function estimateHistoryTokens"),
  );
  assert.match(replacementSource, /projectRuntimeCompactionItems\(/);
});
