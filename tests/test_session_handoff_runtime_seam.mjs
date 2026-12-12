import { readFile } from "node:fs/promises";
import assert from "node:assert/strict";
const app = await readFile(new URL("../src/App.tsx", import.meta.url), "utf8");
const submit = await readFile(new URL("../src/features/chat/turns/submit-composer-turn.ts", import.meta.url), "utf8") + app.slice(app.indexOf("async function submitMessage("), app.indexOf("function handleConversationMouseUp("));
assert.doesNotMatch(submit, /sessionHandoff\.consume|promptPrefix|\[Session handoff context\]/,
  "the backend consumes handoff context separately from the input submitted by the composer");
assert.match(submit, /id: nextClientTurnId,\s*chatId: ownerChatId,/);
assert.match(submit, /text: message,/);
await import("./test_session_handoff_owner_race.mjs");
console.log("session handoff runtime seam contract passed");
