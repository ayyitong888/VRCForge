// Run against the local production build. Every request stays inside Playwright.
const assert = require("node:assert/strict");
const path = require("node:path");
const { chromium } = require("playwright");

const origin = "http://127.0.0.1:1420";
const timestamp = "2026-01-01T00:00:00Z";
const source = { storeId: "chat.app", scope: "app", exists: true, status: "ok", digest: "a".repeat(64) };
const chat = {
  id: "history", title: "Context read fixture", sessionId: "session", projectPath: "",
  projectType: "general", createdAt: timestamp, updatedAt: timestamp, revision: 0,
};
const items = [{ id: "earlier", type: "user", text: "Readable history", createdAt: timestamp }];
const metadata = {
  chatDigests: { history: "b".repeat(64) },
  chatMetadataShapes: { history: Object.fromEntries(Object.keys(chat).map(key => [key, true])) },
};
const apiConfig = { configured: true, provider: "openai", model: "gpt-4.1", api_type: "auto", credentialFingerprint: "fixture" };
const health = { ok: true, version: "fixture", components: {}, projects: { projects: [] }, state: {} };
const sent = [];
let contextReads = 0;

async function handleRequest(route) {
  const request = route.request();
  const { origin: host, pathname, searchParams } = new URL(request.url());
  if (host === origin && (pathname === "/" || pathname.startsWith("/assets/") || pathname.startsWith("/vrcforge-startup-"))) {
    return route.fulfill({ path: path.join(__dirname, "../dist", pathname === "/" ? "index.html" : pathname) });
  }
  if (host !== "http://127.0.0.1:8757" || !pathname.startsWith("/api/")) return route.abort();
  const headers = { "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*" };
  let json = { ok: true, tasks: [], actions: [], questions: [], runs: [], items: [], sources: [], settings: {}, approvals: [] };
  if (pathname.endsWith("/bootstrap")) json = { ok: true, app: { name: "VRCForge" }, health, apiConfig, permission: { pending: [] }, approvals: [] };
  if (pathname.endsWith("/runtime/continuations")) json = [];
  if (pathname.endsWith("/connectors")) json = { ok: true, gateway: { enabled: false }, clients: {}, connectorActions: {}, clientConfigs: {} };
  if (pathname.endsWith("/chatgpt/status")) json = { accounts: [], pending: false };
  if (pathname.endsWith("/memory/review")) json = { ok: true, runStatus: { state: "idle" }, candidates: [] };
  if (pathname === "/api/app/chats") {
    if (searchParams.has("catalog")) {
      json = { ok: true, sources: [source], entries: [{ ...chat, sourceStoreId: source.storeId, sourceProjectPath: "" }],
        recoveries: [], pendingChatIds: [], writeBlocked: false };
    } else {
      if (searchParams.has("context") && ++contextReads === 1) {
        return route.fulfill({ headers, status: 409, json: { detail: { code: "chat_turn_source_unavailable", itemId: "earlier" } } });
      }
      json = { ok: true, sourceRevision: source, chats: [{ ...chat, items }], itemOrder: ["earlier"],
        hasOlder: false, nextBefore: null, nextAfter: null, ...metadata };
    }
  }
  if (pathname === "/api/app/chats/single") json = { ok: true, sourceRevisions: [source], ...metadata };
  if (pathname === "/api/app/agent/message") {
    const body = request.postDataJSON();
    sent.push(body.message);
    json = { ok: true, sessionId: body.session_id, clientTurnId: body.clientTurnId, turnId: "turn", status: "completed",
      timeline: [{ id: "reply", kind: "assistant", sequence: 1, timestamp, payload: { phase: "final_answer", status: "completed", summary: "Sent once" } }],
      observe: {}, plan: { reply: "Sent once", summary: "Sent once", nextStep: "done", planner: "runtime", shellNeeded: false } };
  }
  return route.fulfill({ json, headers });
}

async function run() {
  const browser = await chromium.launch({ channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge", headless: true });
  try {
    const page = await browser.newPage({ locale: "en-US", serviceWorkers: "block" });
    page.setDefaultTimeout(6000);
    await page.addInitScript(() => localStorage.setItem("vrcforge_onboarded", "true"));
    await page.routeWebSocket("**/*", socket => socket.close());
    await page.route("**/*", handleRequest);
    await page.goto(origin);
    await page.getByText(chat.title, { exact: true }).first().click();
    const history = page.locator("[data-chat-history-scroll]").first();
    await history.getByText("Readable history").waitFor();
    const input = page.locator("[data-chat-composer-dock] textarea").first();
    const draft = "Retry this after recovery";
    await input.fill(draft);
    await input.press("Enter");
    await history.getByText("Part of this chat’s history is unavailable. Your message wasn’t sent.", { exact: true }).waitFor();
    assert.equal(await input.inputValue(), draft);
    assert.deepEqual(sent, []);
    await input.press("Enter");
    await history.getByText("Sent once", { exact: true }).first().waitFor();
    assert.equal(contextReads, 2);
    assert.deepEqual(sent, [draft]);
    console.log("PASS readable display, rejected full context, retained draft and exactly one recovered send");
  } finally {
    await browser.close();
  }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
