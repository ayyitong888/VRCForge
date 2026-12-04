import assert from "node:assert/strict";
import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { build } from "esbuild";
import { chromium } from "playwright";

const receipt = process.env.VRCFORGE_CONTINUATION_RECEIPT
  ? JSON.parse(await readFile(process.env.VRCFORGE_CONTINUATION_RECEIPT, "utf8"))
  : { schema: "vrcforge.runtime_turn_event.v1", continuationSource: "foreground_completed",
    sessionId: "lifecycle-session", clientTurnId: "client", turnId: "run", plan: { reply: "settled" } };
assert.equal(receipt.continuationSource, "foreground_completed");
const { outputFiles } = await build({
  stdin: { loader: "tsx", resolveDir: process.cwd(), contents: `
import React, { useState } from "react";
import { createRoot } from "react-dom/client";
import { useRuntimeTurnContinuationDelivery } from "./src/hooks/use-runtime-turn-continuation";
const receipt = ${JSON.stringify(receipt)};
const stream = { id: "stream", type: "streaming", clientTurnId: receipt.clientTurnId, turnId: receipt.turnId, text: "" };
const owner = { id: "owner", sessionId: receipt.sessionId, items: [stream] };
// Observe the actual retaining container in the isolated test realm.
const original = Map.prototype.set;
Map.prototype.set = function(key, value) {
  if (value === receipt || value?.event === receipt) window.pending = this;
  return original.call(this, key, value);
};
window.deliveries = [];
function Harness() {
  const [chats, setChats] = useState([owner]);
  const [endpoint, setEndpoint] = useState("a");
  const deliver = useRuntimeTurnContinuationDelivery({ endpoint, chats, catalogChats: chats,
    appendToChat: (id, item) => setChats(rows => rows.map(chat => chat.id === id ? {...chat, items:[...chat.items,item]} : chat)),
    onContinuation: event => window.deliveries.push(event.continuationSource) });
  window.defer = () => deliver(receipt);
  window.cancel = () => deliver({ ...receipt, dispatchStopped: true, continuationSource: "foreground_interrupted" });
  window.replace = (mode) => setChats(mode === "delete" ? [] : mode === "alias" ? [{...owner,id:"alias"}]
    : [{...owner,items: mode === "ready" ? [] : [{...stream, turnId: mode === "retry" ? "new-run" : stream.turnId}]}]);
  window.changeEndpoint = () => setEndpoint(value => value + "b");
  return null;
}
const root = createRoot(document.getElementById("root"));
root.render(<Harness />);
window.unmount = () => root.unmount();` },
  bundle: true, write: false, format: "iife", jsx: "automatic",
});
const server = createServer((_req, res) => res.end('<div id="root"></div><script>' +
  outputFiles[0].text.replaceAll("</script", "<\\/script") + "</script>"));
await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
let browser;
try {
  browser = await chromium.launch({ channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge", headless: true });
  const page = await browser.newPage();
  for (const mode of ["ready", "cancel", "retry", "alias", "delete", "endpoint", "unmount"]) {
    await page.goto("http://127.0.0.1:" + server.address().port);
    await page.waitForFunction(() => Boolean(window.defer));
    assert.equal(await page.evaluate(() => window.defer()), false);
    assert.equal(await page.evaluate(() => window.pending.size), 1);
    await page.evaluate(mode => {
      if (mode === "cancel") window.cancel();
      else if (mode === "endpoint") window.changeEndpoint();
      else if (mode === "unmount") window.unmount();
      else window.replace(mode);
    }, mode);
    await page.waitForFunction(() => window.pending.size === 0);
    assert.deepEqual(await page.evaluate(() => window.deliveries), mode === "ready" ? ["foreground_completed"]
      : mode === "cancel" ? ["foreground_interrupted"] : []);
  }
  console.log("Deferred foreground receipts: 1 -> 0 on settlement, cancellation, retry, owner removal, endpoint switch and unmount.");
} finally {
  await browser?.close();
  await new Promise(resolve => server.close(resolve));
}
