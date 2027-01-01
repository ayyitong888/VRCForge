import assert from "node:assert/strict";
import test from "node:test";
import { deliveryPage, loadChatModules } from "./fixtures/chat-delivery.mjs";

const { normalizeCompactionRecovery, mergeCompactionRecovery, buildChatHistory, collectCompactionRecovery,
  prepareTurnRequest, classifySteerReceipt, applyRuntimeResponseToChat } = await loadChatModules(`
  export { normalizeCompactionRecovery, mergeCompactionRecovery } from "./src/lib/context-compaction";
  export { buildChatHistory, collectCompactionRecovery } from "./src/lib/conversation-utils";
  export { prepareTurnRequest } from "./src/features/chat/turns/prepare-turn-request";
  export { classifySteerReceipt, applyRuntimeResponseToChat } from "./src/features/chat/turns/turn-receipt";
`);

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


const second = { ...first, sourceDigest: "source-b", summaryDigest: "summary-b", summary: "two" };
const t = key => key;
const chat = { id: "chat", revision: 1, sessionId: "session", projectPath: "", items: [
  { id: "old", type: "compact", text: "earlier", compactionRecovery: [first], status: "completed" },
  { id: "answer", type: "question_answer", questionId: "q", question: "Which?", text: "Original" },
  { id: "last", type: "agent", response: { sessionId: "session", clientTurnId: "last",
    plan: { publicMessages: [{ id: "public", phase: "final_answer", text: "Last public answer" }] } } },
  { id: "new", type: "user", text: "Fresh input", clientTurnId: "new" },
] };

function checkProjection(items) {
  const marker = items.filter(item => item.type === "compact").at(-1);
  assert.deepEqual(marker.compactionRecovery, [first, second]);
  assert.deepEqual(collectCompactionRecovery(items), [first, second]);
  assert.equal(marker.lastPublicItemId, "last");
  assert.deepEqual(marker.summarizedItemIds, ["old"]);
  const history = buildChatHistory(items, t);
  assert.equal(history.filter(entry => entry.messageId === "question-answer:q").length, 1);
  assert.equal(history.filter(entry => entry.text === "Last public answer").length, 1);
  assert.ok(history.some(entry => entry.text.endsWith("New handoff")));
  assert.doesNotMatch(JSON.stringify(history), /source-a|summary-b|tail|compactionRecovery/);
}

test("runtime replacement preserves answers and merges recovery outside ordinary history", () => {
  const turn = { id: "new", text: "Fresh input", attachments: [] };
  const request = prepareTurnRequest({ chat, chatId: chat.id, turn, startedAt: Date.now(), t });
  assert.ok(request.summarizedSourceItemIds.has("answer"));
  assert.ok(!request.history.some(entry => entry.text === turn.text));
  const response = { sessionId: "session", clientTurnId: "new", turnId: "response", plan: { nextStep: "done" },
    contextCompaction: { applied: true, summary: "New handoff", recovery: [second] } };
  const result = applyRuntimeResponseToChat(chat, {
    turn, response, responseTurnId: response.turnId, startedAt: Date.now(), request, t,
    steer: classifySteerReceipt(response, new Map(), chat.id, chat.sessionId), touchChat: c => c,
  });
  assert.equal(result.midTurnCompactionApplied, true);
  checkProjection(result.chat.items);
});

test("manual compaction persists the same recovery and public reply through the controller", async () => {
  await deliveryPage(`
    import { useContextCompactionController } from "./src/features/chat/turns/use-context-compaction-controller";
    let chat = ${JSON.stringify(chat)};
    function Harness() {
      const { compactChat } = useContextCompactionController({
        readContextChat: async () => chat, getChatById: () => chat,
        updateChatIfRevision: (id, revision, update) => {
          if (id !== chat.id || revision !== chat.revision) return false;
          chat = { ...update(chat), revision: revision + 1 };
          return true;
        },
        updateChat: (id, update) => { chat = update(chat); },
        persistChatsNow: async () => { window.saved = structuredClone(chat.items); },
        setError: message => { throw new Error(message); },
      });
      window.compact = () => compactChat({ chatId: chat.id, endpoint: location.origin });
      return null;
    }
    render(<Harness/>);
  `, async page => {
    let body;
    await page.route("**/api/app/agent/compact", route => {
      body = route.request().postDataJSON();
      return route.fulfill({ json: { ok: true, summary: "New handoff", recovery: [second] } });
    });
    const result = await page.evaluate(() => window.compact());
    assert.equal(result.status, "applied");
    assert.ok(body.history.some(entry => entry.messageId === "question-answer:q"));
    checkProjection(await page.evaluate(() => window.saved));
  });
});
