import assert from "node:assert/strict";
import fs from "node:fs";

// Runtime behavior is exercised through the mounted useChatSessions hook in
// test_chat_delete_stale_autosave_browser.mjs. Keep only the transport contract
// here so a hook refactor does not duplicate its behavior in a source slicer.
const appSource = fs.readFileSync("src/lib/api/app.ts", "utf8");

assert.ok(appSource.includes('"delete_chat_permanently"'), "desktop transport must use the typed delete command");
assert.ok(appSource.includes('method: "DELETE"'), "HTTP transport must use DELETE");
assert.ok(appSource.includes("/api/app/agent/chats/${encodeURIComponent(chatId)}"), "HTTP transport must URL-encode the runtime session id");

console.log("chat deletion transport contract: ok");
