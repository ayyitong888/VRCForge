import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React, { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { flushSync } from "react-dom";
    import {scheduleInputPrediction, predictionSnapshot} from "./src/lib/input-prediction-scheduler";
    import { chatInputPredictionOwner, useChatInputPrediction } from "./src/hooks/use-chat-input-prediction";
    function View({ chatId, turnId }) {
      const owner = chatInputPredictionOwner(location.origin, chatId, "session-" + chatId);
      const prediction = useChatInputPrediction({
        endpoint: location.origin, owner, provider: "fixture", model: "fixture",
        eligible: true, busy: false, hasDraft: false,
        latestReply: { owner, turnId, context: { recent_user_messages: ["Apply the change"], assistant_tail: turnId } },
      });
      window.invalidatePrediction = prediction.onInputActivity;
      return <output id="suggestion">{prediction.suggestion || ""}</output>;
    }
    function Harness() {
      const [visible, setVisible] = useState(false);
      const [chatId, setChatId] = useState("chat-scheduler");
      const [turnId, setTurnId] = useState("cached-turn");
      const owner = chatInputPredictionOwner(location.origin, chatId, "session-" + chatId);
      window.backgroundReceipt = () => scheduleInputPrediction({ endpoint: location.origin, owner, provider: "fixture", model: "fixture" },
        { owner, turnId, context: { recent_user_messages: ["Apply the change"], assistant_tail: turnId } });
      window.cached = () => predictionSnapshot(owner)?.suggestion;
      window.setVisible = setVisible;
      window.setChat = setChatId;
      window.setTurn = setTurnId;
      return visible ? <View chatId={chatId} turnId={turnId} /> : null;
    }
    let root;
    window.mount = () => flushSync(() => window.setVisible(true));
    window.unmount = () => flushSync(() => window.setVisible(false));
    root = createRoot(document.getElementById("root"));
    root.render(<Harness/>);
  ` },
  bundle: true, write: false, format: "iife", jsx: "automatic",
});
const requests = [];
const pending = new Map();
const release = tail => pending.get(tail)?.();
const server = createServer(async (req, res) => {
  if (req.method === "POST" && req.url.endsWith("/chat/input-prediction")) {
    let body = "";
    for await (const chunk of req) body += chunk;
    const payload = JSON.parse(body);
    requests.push(payload);
    if (["slow", "invalidate"].includes(payload.assistant_tail)) {
      await new Promise(resolve => pending.set(payload.assistant_tail, resolve));
    }
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify({ suggestion: `suggestion:${payload.assistant_tail}` }));
    return;
  }
  if (req.method === "POST" && req.url.endsWith("/chat/input-prediction/cancel")) { res.end("{}"); return; }
  res.end(`<div id="root"></div><script>${bundle.outputFiles[0].text}</script>`);
});
await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
let browser;
try {
  browser = await chromium.launch({ channel: "msedge", headless: true });
  const page = await browser.newPage();
  const initialRequest = page.waitForRequest(request => request.url().endsWith("/chat/input-prediction"));
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.waitForFunction(() => typeof window.setTurn === "function");
  const suggestion = () => page.locator("#suggestion").textContent();

  // A completed request survives an unmounted Composer and is rendered on remount.
  assert.equal(await page.locator("#suggestion").count(), 0);
  await page.evaluate(() => window.backgroundReceipt());
  await initialRequest;
  await page.waitForFunction(() => window.cached() === "suggestion:cached-turn");
  await page.evaluate(() => window.mount());
  await page.waitForFunction(() => document.querySelector("#suggestion")?.textContent === "suggestion:cached-turn");
  assert.equal(await suggestion(), "suggestion:cached-turn");

  // An in-flight request is not cancelled by unmount; remount observes its eventual completion.
  const slowRequest = page.waitForRequest(request => request.postDataJSON()?.assistant_tail === "slow");
  await page.evaluate(() => window.setTurn("slow"));
  await slowRequest;
  await page.evaluate(() => window.unmount());
  await page.waitForFunction(() => !document.querySelector("#suggestion"));
  await page.evaluate(() => window.mount());
  release("slow");
  await page.waitForFunction(() => document.querySelector("#suggestion")?.textContent === "suggestion:slow");
  assert.equal(await suggestion(), "suggestion:slow");

  // Switching to another owner naturally schedules that owner's latest reply.
  const otherRequest = page.waitForRequest(request => request.postDataJSON()?.assistant_tail === "other-turn");
  await page.evaluate(() => { window.setChat("chat-other"); window.setTurn("other-turn"); });
  await otherRequest;
  await page.waitForFunction(() => document.querySelector("#suggestion")?.textContent === "suggestion:other-turn");

  // Invalidating an in-flight same-turn request prevents a stale completion from resurfacing.
  const invalidateRequest = page.waitForRequest(request => request.postDataJSON()?.assistant_tail === "invalidate");
  await page.evaluate(() => window.setTurn("invalidate"));
  await invalidateRequest;
  await page.evaluate(() => window.invalidatePrediction());
  release("invalidate");
  await page.waitForFunction(() => document.querySelector("#suggestion")?.textContent !== "suggestion:invalidate");
  assert.notEqual(await suggestion(), "suggestion:invalidate");

  // A new turn with no cache produces exactly one new backend request.
  const before = requests.length;
  const freshRequest = page.waitForRequest(request => request.postDataJSON()?.assistant_tail === "fresh-turn");
  await page.evaluate(() => window.setTurn("fresh-turn"));
  await freshRequest;
  await page.waitForFunction(() => document.querySelector("#suggestion")?.textContent === "suggestion:fresh-turn");
  assert.equal(requests.length, before + 1);
  assert.deepEqual(requests.map(item => item.assistant_tail), ["cached-turn", "slow", "other-turn", "invalidate", "fresh-turn"]);
  console.log("PASS scheduler: real hook cache, in-flight remount, owner switch, invalidation, fresh-turn request");
} finally {
  release("slow");
  release("invalidate");
  await browser?.close();
  server.closeAllConnections();
  await new Promise(resolve => server.close(resolve));
}
