import assert from "node:assert/strict";
import { build } from "esbuild";
import { clearMocks, mockIPC } from "@tauri-apps/api/mocks";

// The sessions hook chooses the owner in test_chat_delete_stale_autosave_browser.
// Exercise the actual client on both transports without deleting a real session.
const { outputFiles } = await build({
  entryPoints: ["src/lib/api/app.ts"], bundle: true, write: false, platform: "node", format: "esm",
});
const { deleteChatPermanentlyApi } = await import("data:text/javascript;base64," + Buffer.from(outputFiles[0].contents).toString("base64"));
const endpoint = "https://chat.test";
const session = "会话 /#?%";
const requests = [];
const original = globalThis.fetch;
globalThis.window = { setTimeout, clearTimeout };
try {
  globalThis.fetch = async (url, init) => {
    requests.push([init.method, url]);
    return Response.json({ ok: true, removed: true });
  };
  assert.deepEqual(await deleteChatPermanentlyApi(endpoint, session), { ok: true, removed: true });
  assert.deepEqual(requests, [["DELETE", endpoint + "/api/app/agent/chats/" + encodeURIComponent(session)]]);
  const calls = [];
  mockIPC((cmd, { request }) => {
    calls.push([cmd, request.chatId]);
    return { ok: true, removed: false };
  });
  assert.deepEqual(await deleteChatPermanentlyApi(endpoint, session), { ok: true, removed: false });
  assert.deepEqual(calls, [["delete_chat_permanently", session]]);
  assert.equal(requests.length, 1, "desktop deletion must not also issue HTTP cleanup");
} finally {
  clearMocks();
  globalThis.fetch = original;
  delete globalThis.window;
}
