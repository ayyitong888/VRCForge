import assert from "node:assert/strict";
import { chromium } from "playwright";
import { build } from "vite";

const { output } = await build({ configLoader: "runner", logLevel: "error", build: { write: false, minify: false } });
const assets = new Map(output.map(item => ["/" + item.fileName, item]));
const createdAt = new Date().toISOString();
const project = { path: "D:/Fixture/Project", name: "DemoProject", projectType: "unity", sources: ["custom"] };
const first = {
  id: "first", sessionId: "first-session", title: "First conversation", projectPath: "", projectType: "general",
  createdAt, updatedAt: createdAt, revision: 0, items: [
    { id: "prompt", type: "user", text: "Please explain the result. vrcforge://chat/second", createdAt },
    { id: "reply", type: "agent", createdAt, response: { ok: true, status: "completed",
      sessionId: "first-session", turnId: "turn", clientTurnId: "client", plan: { reply: "A selectable reply.", nextStep: "done",
        publicMessages: [{ id: "answer", phase: "final_answer", text: "A selectable reply." }] },
      contextUsage: { exact: true, lastInputTokens: 16000, inputTokens: 16000, outputTokens: 200, requestCount: 1 } } },
  ],
};
const second = { ...first, id: "second", sessionId: "second-session", title: "Second conversation",
  items: [{ id: "other", type: "user", text: "Other conversation text", createdAt }] };
const chats = [first, second];
const worker = { id: "worker", displayName: "First worker", task: "Read", role: "llm_readonly", status: "completed",
  parentChatId: first.id, parentSessionId: first.sessionId, parentTurnId: "turn", parentClientTurnId: "client",
  revision: 1, createdAt, summary: "Worker result" };
const apiConfig = { configured: true, provider: "openai", api_type: "responses", base_url: "https://fixture.invalid",
  model: "fixture", apiKeyPresent: true, credentialFingerprint: "fixture", contextWindowSource: "default", effectiveContextWindow: 128000 };
const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage({ viewport: { width: 1550, height: 900 }, reducedMotion: "reduce", locale: "en-US" });
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.addInitScript(() => {
    localStorage.setItem("vrcforge_onboarded", "true");
    localStorage.setItem("vrcforge-locale", "en-US");
    localStorage.setItem("vrcforge_startup_animation", "false");
  });
  await page.routeWebSocket("**/*", socket => socket.close());
  await page.route("**/*", async route => {
    const url = new URL(route.request().url());
    if (url.hostname === "fixture.test") {
      const item = assets.get(url.pathname === "/" ? "/index.html" : url.pathname);
      if (!item) return route.abort();
      const contentType = item.type === "chunk" ? "text/javascript" : item.fileName.endsWith(".css") ? "text/css" : "text/html";
      return route.fulfill({ contentType, body: item.type === "chunk" ? item.code : item.source });
    }
    if (!url.pathname.startsWith("/api/")) return route.abort();
    let json = { ok: true, tasks: [], actions: [], questions: [], runs: [], items: [], sources: [], settings: {}, approvals: [] };
    if (url.pathname === "/api/app/bootstrap") {
      const health = { ok: true, version: "fixture", components: {}, projects: { projects: [project] }, state: {} };
      json = { ok: true, app: { name: "VRCForge" }, health, apiConfig, permission: { pending: [] }, approvals: [] };
    } else if (url.pathname === "/api/app/chats") {
      const selected = url.searchParams.get("chatId");
      json = { ok: true, entries: chats.map(chat => ({ ...chat, sourceStoreId: "app", sourceProjectPath: chat.projectPath })),
        sources: [], recoveries: [], pendingChatIds: chats.map(chat => chat.id),
        chats: chats.filter(chat => !selected || chat.id === selected) };
    } else if (url.pathname === "/api/app/sub-agents") {
      json = { ok: true, tasks: [worker], count: 1, roles: [] };
    } else if (url.pathname === "/api/app/sub-agents/worker") {
      json = { ok: true, task: worker };
    } else if (url.pathname === "/api/app/runtime/continuations") json = [];
    else if (url.pathname === "/api/app/agent/memory/review") json = { ok: true, runStatus: { state: "idle" }, candidates: [] };
    else if (url.pathname === "/api/app/agent-notes") json = { content: "", path: "" };
    else if (url.pathname === "/api/models") json = { provider: apiConfig.provider, models: [{ id: "fixture" }, { id: "another" }] };
    else if (url.pathname === "/api/chatgpt/status") json = { accounts: [], pending: false };
    else if (url.pathname === "/api/app/provider/reasoning-variants") json = { variants: [] };
    else if (url.pathname === "/api/app/external-agent/connectors") json = { gateway: {}, clients: {}, connectorActions: {}, clientConfigs: {} };
    else if (url.pathname === "/api/app/advanced-settings/developer-challenge") json = { challengeId: "fixture-developer", waitMs: 100 };
    else if (url.pathname === "/api/app/advanced-settings" && route.request().method() === "POST") {
      json = { ok: true, settings: route.request().postDataJSON() };
    } else if (url.pathname === "/api/app/provider/test") json = { ok: true, capability: "text", status: "passed", message: "Connected", credentialFingerprint: "fixture" };
    return route.fulfill({ json, headers: { "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*" } });
  });

  await page.goto("http://fixture.test/", { waitUntil: "domcontentloaded" });
  const firstChat = page.getByText(first.title, { exact: true }).first();
  const secondChat = page.getByText(second.title, { exact: true }).first();
  await firstChat.click();
  const quote = page.getByRole("button", { name: "Add to Chat", exact: true });
  const model = page.getByRole("button", { name: /Change model, currently fixture/ });
  const answer = page.locator("[data-chat-quote-content]").filter({ hasText: "A selectable reply." });
  const selectText = async () => {
    await answer.evaluate(node => {
      const range = document.createRange();
      range.selectNodeContents(node);
      window.getSelection().removeAllRanges();
      window.getSelection().addRange(range);
      node.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
    });
    await quote.waitFor();
    assert.equal(await page.evaluate(() => window.getSelection().toString().trim()), "A selectable reply.");
  };
  const retired = async () => {
    await quote.waitFor({ state: "detached" });
    assert.equal(await page.evaluate(() => window.getSelection().rangeCount), 0);
  };

  await answer.waitFor();
  assert.equal(await page.locator("[data-chat-usage-panel], [data-usage-summary]").count(), 0,
    "the reply contains usage data but must not render its own usage panel");
  const meter = page.locator("[data-context-meter]");
  assert.equal(await meter.getAttribute("data-context-percent"), "unknown", "a default work budget is not a provider ceiling");
  const status = page.locator('[data-vrcforge-status="external-agent"]');
  await selectText();
  await status.getByText(/Not tested/).dispatchEvent("click");
  await status.getByText("Internal API connected").waitFor();

  // Keyboard activation skips the outside pointerdown listener. Changing the
  // owner must itself retire the floating toolbar as well as the DOM range.
  assert.equal(await quote.isVisible(), true, "provider updates in the same conversation preserve the selection");
  await page.setViewportSize({ width: 1520, height: 880 });
  assert.equal(await quote.isVisible(), true, "layout changes in the same conversation retain its quote");
  assert.equal(await page.evaluate(() => window.getSelection().toString().trim()), "A selectable reply.");
  await page.locator('a[href="vrcforge://chat/second"]').first().press("Enter");
  await page.getByText("Other conversation text", { exact: true }).first().waitFor();
  await retired();
  await firstChat.click();
  await selectText();
  await page.getByRole("button", { name: "New Project", exact: true }).dispatchEvent("click");
  await page.getByRole("dialog").waitFor();
  await retired();
  await page.keyboard.press("Escape");
  await page.getByRole("dialog").waitFor({ state: "detached" });
  await retired();
  await selectText();
  await page.locator('[data-subagent-status="completed"]').first().dispatchEvent("click");
  const panel = page.locator("[data-vrcforge-subagent-workspace-surface]");
  await panel.waitFor();
  await retired();
  await panel.getByRole("button", { name: "Close", exact: true }).click();
  await panel.waitFor({ state: "detached" });
  await retired();

  const dock = page.locator("[data-chat-composer-dock]");
  await dock.getByRole("button", { name: "Restricted", exact: true }).click();
  const auto = dock.getByText("Auto Approve", { exact: true });
  await auto.waitFor();
  const outside = await secondChat.boundingBox();
  await page.mouse.click(outside.x + outside.width / 2, outside.y + outside.height / 2);
  await auto.waitFor({ state: "detached" });
  assert.equal(await answer.isVisible(), true);
  await page.getByText(project.name, { exact: true }).first().hover();
  await page.getByRole("button", { name: "Project menu" }).first().click();
  await page.getByRole("menu").waitFor();
  const trigger = await model.boundingBox();
  await page.mouse.click(trigger.x + trigger.width / 2, trigger.y + trigger.height / 2);
  await page.getByRole("menu").waitFor({ state: "detached" });
  assert.equal(await model.isVisible(), true);

  await selectText();
  await model.dispatchEvent("click");
  const picker = page.locator('[data-onboarding-provider="model"]').getByRole("combobox");
  await picker.waitFor();
  await retired();
  await picker.click();
  await page.getByRole("option", { name: "another" }).waitFor();
  await page.getByRole("button", { name: "Back to App" }).dispatchEvent("click");
  await answer.waitFor();
  assert.equal(await page.getByRole("listbox").count(), 0);
  await retired();
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("button", { name: "About & Support", exact: true }).click();
  await page.locator("[data-vrcforge-developer-toggle]").click();
  const confirmation = page.locator("[data-vrcforge-developer-confirm]");
  await confirmation.waitFor();
  assert.equal(await confirmation.isDisabled(), true);
  const enabled = page.waitForRequest(request => request.url().endsWith("/advanced-settings") && request.method() === "POST", { timeout: 12000 });
  await confirmation.click({ timeout: 10000 });
  const settings = (await enabled).postDataJSON();
  assert.equal(settings.developerOptionsEnabled, true);
  assert.equal(settings.developerChallengeId, "fixture-developer", "the app must submit the issued challenge ID");
  assert.deepEqual(errors, []);
  console.log("PASS real chat selection, modal and menu ownership, verified provider status, and transcript usage placement");
} finally {
  await browser.close();
}
