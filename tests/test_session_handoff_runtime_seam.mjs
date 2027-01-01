import assert from "node:assert/strict";
import { build } from "esbuild";

const bundle = await build({
  entryPoints: ["src/features/chat/turns/submit-composer-turn.ts"], bundle: true, write: false, format: "esm", platform: "node",
});
const { submitComposerTurn } = await import(`data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].contents).toString("base64")}`);
const ownerChatId = "target-B";
const message = "用户原文\nKeep the exact format.";
const owner = { id: ownerChatId, sessionId: "session-B", items: [{ type: "handoff_card", handoffId: "handoff-1" }] };
const submitted = [];
const finished = [];
const original = globalThis.fetch;
globalThis.fetch = () => assert.fail("The composer must not fetch handoff context independently");
try {
  for (const deliveryMode of ["queue", "steer"]) {
    assert.equal(await submitComposerTurn({ ownerChatId, owner, deliveryMode, message, attachments: [] }, {
      submitTurn: async (turn, options) => {
        assert.equal(turn.chatId, ownerChatId);
        assert.equal(turn.text, message);
        assert.equal(options.deliveryMode, deliveryMode);
        assert.ok(turn.id && turn.id !== owner.id && turn.id !== owner.sessionId);
        submitted.push(turn.id);
        return deliveryMode === "queue" ? "queued" : "steered";
      },
      getChatById: (id) => id === ownerChatId ? owner : undefined,
      finishSubmission: (...result) => finished.push(result),
      reportFailure: (error) => { throw error; },
    }), true);
  }
  assert.equal(new Set(submitted).size, 2);
  assert.deepEqual(finished, [[true, ownerChatId], [true, ownerChatId]]);
} finally {
  globalThis.fetch = original;
}
await import("./test_session_handoff_owner_race.mjs");
console.log("PASS: the composer submits the original text and an independent client turn ID.");
