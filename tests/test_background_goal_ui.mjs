import assert from "node:assert/strict";
import fs from "node:fs";
import { chromium } from "playwright";
import { build } from "esbuild";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, history, openWorkspace, unity } from "./test_sidebar_project_navigation_ui.mjs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { assertLocaleKeysAndPlaceholders, flattenLocale } from "./fixtures/locale-contract.mjs";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const read = (relative) => fs.readFileSync(path.join(root, relative), "utf8");

const capability = JSON.parse(read("src-tauri/capabilities/main-window.json"));
assert.ok(capability.permissions.includes("notification:default"));

// Replay the whole application's HTTP path, including the visible owner and the notification setting.
const owner = history("owner", unity), other = history("unrelated", unity);
const sensitive = { response: "PRIVATE-REPLY", error: "PRIVATE-ERROR", summary: "PRIVATE-SUMMARY",
  baseUrl: "PRIVATE-ENDPOINT", detail: "PRIVATE-DETAIL", resumePrompt: "PRIVATE-PROMPT" };
const recent = ["failed", "denied", "materialized", "completed"].map((state, i) => ({
  ...sensitive, state, chatId: owner.id, deliveryId: "receipt-" + i, revision: 20 + i, recapRevision: 10 + i,
  phase: "provider_call", attempt: 2, maxAttempts: 3, failureLabel: i ? undefined : "network",
  completedAt: "2026-01-01T00:00:00Z", usage: i ? { totalTokens: 91, costUnavailableReason: "pricing_not_configured" }
    : { totalTokens: 84, cost: 1.25, currency: "USD" },
}));
const warnings = Array.from({length: 5}, (_, i) => ({
  ...sensitive, warningKey: "provider-" + i, status: "provider_unavailable", provider: "Connection " + i, count: i + 1,
}));
const fixture = await createStartupBrowserFixture();
try {
  const { page, requests, errors } = await openWorkspace(fixture.openStartup, {
    chats: [owner, other], selectedProjectPath: unity.path,
    beforeNavigate: page => page.addInitScript(() => {
      // Simulate a window that hasn't received focus yet, without switching the user's actual window.
      Object.defineProperty(document, "hasFocus", { configurable: true, value: () => false });
    }),
    respond: async ({ path, body, method }, route) => {
      const reply = async json => { await route.fulfill({ json }); return true; };
      if (path === "/api/app/agent/goals/background") return reply({
        ok: true, recent, deliveries: recent, unread: recent, unreadByChat: { [owner.id]: 4 },
        providerWarnings: [...warnings, warnings[0], { warningKey: "acknowledged", count: 1, acknowledgedRevision: 1 }],
      });
      if (path === "/api/app/agent/goals/background/ack") return reply({
        ok: true, recent: [], unread: [], unreadByChat: {}, providerWarnings: [], totalUnread: 0,
      });
      if (path === "/api/app/agent/memory/review") return reply({ ok: true, runStatus: { state: "idle" }, candidates: [] });
      if (path === "/api/app/advanced-settings" && method === "POST") return reply({ ok: true, settings: body });
    },
  });
  const row = page.locator('[data-vrcforge-chat-id="owner"]');
  await row.click();
  const card = page.locator("[data-background-goal-catch-up]");
  const receipts = card.locator("[data-background-goal-delivery-id]");
  const warningCards = card.locator("[data-background-goal-provider-warning-key]");
  const acks = () => requests.filter(({path}) => path === "/api/app/agent/goals/background/ack").map(({body}) => body);
  await receipts.first().waitFor();
  assert.equal(await row.locator("[data-background-goal-unread]").innerText(), "4");
  assert.equal(await receipts.count(), 3);
  assert.equal(await warningCards.count(), 5);
  assert.equal(acks().length, 0);
  assert.doesNotMatch(await card.innerHTML(), /PRIVATE-|acknowledged/);
  const first = await receipts.first().innerText();
  for (const value of [en.goal.backgroundFailed, en.goal.backgroundPhaseProviderCall, en.goal.backgroundFailureNetwork,
    "Attempt 2 of 3", "84 tokens", "1.25"]) assert.ok(first.includes(value), first);
  assert.ok((await receipts.nth(1).innerText()).includes(en.goal.backgroundCostPricingNotConfigured));
  assert.ok((await receipts.nth(2).innerText()).includes(en.goal.backgroundCompleted));

  const receiptAck = page.waitForRequest(req => req.url().endsWith("/goals/background/ack") && req.postDataJSON().kind === "recap");
  const warningAck = page.waitForRequest(req => req.url().endsWith("/goals/background/ack") && req.postDataJSON().kind === "provider");
  await page.evaluate(() => { delete document.hasFocus; window.dispatchEvent(new Event("focus")); });
  const [seen, warned] = (await Promise.all([receiptAck, warningAck])).map(req => req.postDataJSON());
  assert.deepEqual(seen, { chatId: owner.id, kind: "recap",
    deliveries: recent.slice(0, 3).map(({deliveryId, revision}) => ({ deliveryId, expectedRevision: revision })) });
  assert.deepEqual(warned, { chatId: owner.id, kind: "provider",
    deliveries: warnings.map(({warningKey, count}) => ({ deliveryId: warningKey, expectedRevision: count })) });
  await row.locator("[data-background-goal-unread]").waitFor({state: "detached"});
  assert.equal(await receipts.count(), 3, "an acknowledgement updates unread state without destroying displayed content");
  assert.equal(await warningCards.count(), 5);
  const dismiss = card.getByRole("button", {name: en.goal.backgroundDismiss});
  const next = page.waitForRequest(req => req.url().endsWith("/goals/background/ack")
    && req.postDataJSON().deliveries?.some(entry => entry.deliveryId === "receipt-3"));
  await dismiss.click();
  await card.locator('[data-background-goal-delivery-id="receipt-3"]').waitFor();
  assert.equal(await receipts.count(), 1, "dismiss only removes displayed updates");
  assert.deepEqual((await next).postDataJSON().deliveries, [{ deliveryId: "receipt-3", expectedRevision: 23 }]);
  await dismiss.click();
  await card.waitFor({ state: "detached" });
  await page.locator('[data-vrcforge-chat-id="unrelated"]').click();
  await page.getByText(other.items[0].text).first().waitFor();
  assert.equal(await receipts.count(), 0);
  await page.getByRole("button", {name: en.sidebar.settings, exact: true}).click();
  await page.getByRole("button", {name: en.settings.navNotifications, exact: true}).click();
  const panel = page.locator('[data-settings-panel="notifications"]');
  await panel.getByText(en.settings.backgroundGoalNotifications, {exact: true}).waitFor();
  const toggle = name => panel.getByRole("button", {name, exact: true}).first();
  await toggle(en.settings.turnOff).click();
  await toggle(en.settings.turnOn).click();
  await toggle(en.settings.turnOff).waitFor();
  assert.deepEqual(requests.filter(req => req.path === "/api/app/advanced-settings" && req.method === "POST")
    .map(({body}) => body.backgroundGoalNotificationsEnabled), [false, true]);
  assert.deepEqual(errors, []);
} finally {
  await fixture.close();
}


// Exercise the scheduler and native delivery through the real hook, with time and IPC isolated.
const native = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { createRoot } from "react-dom/client";
    import { mockIPC } from "@tauri-apps/api/mocks";
    import { initializeI18n } from "./src/i18n";
    import { useBackgroundGoalRuns } from "./src/features/attention/use-background-goal-runs";
    import { backgroundGoalNotificationBodyKey } from "./src/lib/background-goal-notifications";
    window.Audio = class { play() { return Promise.resolve(); } pause() {} };
    const calls = [], started = [], finish = {};
    const entry = (deliveryId, age) => ({
      deliveryId, chatId: "owner", revision: age, eligibleAt: new Date(Date.now() - age * 1000).toISOString(),
    });
    const pending = [entry("second", 2), entry("first", 3), entry("first", 3), entry("third", 1)];
    const own = { ...entry("own", 11), status: "denied" };
    const foreign = { ...entry("foreign", 10), chatId: "other", status: "failed", toastRevision: 5, error: "PRIVATE-ERROR" };
    window.log = { calls, started, finish, own, foreign };
    window.disposition = "reject";
    window.notifyKind = backgroundGoalNotificationBodyKey;
    mockIPC(async (cmd, {request}) => {
      calls.push({ cmd, request: structuredClone(request) });
      if (cmd === "fetch_recoverable_agent_goal_deliveries") return {ok:true, deliveries:pending};
      if (cmd === "fetch_due_agent_goals") return {ok:true, goals:[{goalId:"ready", chatId:"owner"}]};
      if (cmd === "wake_agent_goal") return {ok:true, delivery:entry("scheduled", 4)};
      if (cmd === "defer_agent_goal_delivery" || cmd === "materialize_agent_goal_delivery") {
        for (let i = pending.length - 1; i >= 0; --i) if (pending[i].deliveryId === request.id) pending.splice(i, 1);
        return {ok:true};
      }
      if (cmd === "fetch_agent_goal_background_state") {
        const completedAt = new Date().toISOString();
        return {ok:true, unread:[own, foreign], recent:[
          {...entry("completed", 6), status:"completed", completedAt},
          {...entry("stored", 7), status:"materialized", completedAt},
        ]};
      }
      if (cmd === "show_background_goal_notification") {
        if (window.disposition === "reject") throw Error("Toast not sent");
        return;
      }
      if (cmd === "acknowledge_agent_goal_background_state") {
        return {ok:true, recent: request.body.kind === "toast" && window.disposition === "accepted"
          ? [{...foreign, toastSentRevision:foreign.toastRevision}] : []};
      }
      throw Error("Unexpected command: " + cmd);
    });
    function Harness({signal}) {
      const {state} = useBackgroundGoalRuns({
        endpoint: "fixture", runtimeConnected: true, chatAvailable: true, ownerChatVisible: true,
        activeChatId: "owner", refreshSignal: signal, notificationsEnabled: true,
        onGoalDelivery: (goal, delivery) => new Promise(resolve => {
          started.push(delivery.deliveryId);
          finish[delivery.deliveryId] = resolve;
        }),
      });
      return <output>{state?.recent?.map(item => item.deliveryId).join(",")}</output>;
    }
    initializeI18n().then(() => {
      const root = createRoot(document.getElementById("root"));
      let signal = 0;
      window.refresh = () => root.render(<Harness signal={++signal}/>);
      window.refresh();
    });
  ` }, bundle: true, write: false, jsx: "automatic", define: { "import.meta.url": "location.href" },
});
const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage({ locale: "en-US" });
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.route("**/*", route => route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' }));
  await page.goto("https://fixture.test/");
  await page.clock.install();
  await page.addScriptTag({content:native.outputFiles[0].text});
  await page.locator("output").waitFor({ state: "attached" });
  const calls = cmd => page.evaluate(cmd => window.log.calls.filter(call => call.cmd === cmd).map(call => call.request), cmd);
  const acks = async kind => (await calls("acknowledge_agent_goal_background_state")).map(req => req.body).filter(body => body.kind === kind);
  const starts = () => page.evaluate(() => window.log.started);
  await page.clock.runFor(1200);
  assert.deepEqual(await starts(), ["first", "second"], "recoveries take priority, oldest eligible first with no duplicates");
  assert.deepEqual((await acks("recap")).flatMap(body => body.deliveries), [{deliveryId:"stored", expectedRevision:7}]);
  assert.equal(await page.locator("output").innerText(), "", "a success witnessed in the active chat stays quiet");
  assert.deepEqual(await calls("show_background_goal_notification"), [{
    title: en.goal.backgroundNotificationTitle, body: en.goal.backgroundNotificationFailed, silent: true,
  }]);
  assert.deepEqual(await acks("toast"), [], "a rejected notification cannot be acknowledged");
  await page.clock.runFor(4000);
  assert.equal((await calls("fetch_recoverable_agent_goal_deliveries")).length, 1, "full lanes do not claim more work");
  await page.evaluate(() => { window.log.finish.first("retry"); window.log.finish.second("persisted"); });
  assert.deepEqual((await calls("defer_agent_goal_delivery")).map(({id,body}) => [id,body]), [["first", {expectedRevision:3}]]);
  assert.deepEqual((await calls("materialize_agent_goal_delivery")).map(({id,body}) => [id,body.chatId]), [["second","owner"]]);
  await page.clock.runFor(5000);
  assert.deepEqual(await starts(), ["first", "second", "third", "scheduled"]);
  assert.equal((await calls("wake_agent_goal"))[0].id, "ready");
  const refresh = async disposition => {
    await page.evaluate(value => { window.disposition = value; window.refresh(); }, disposition);
    await page.clock.runFor(1200);
  };
  await refresh("unconfirmed");
  await refresh("accepted");
  await refresh("accepted");
  assert.equal((await calls("show_background_goal_notification")).length, 3, "only a confirmed toast revision suppresses retries");
  assert.deepEqual((await acks("toast")).map(({chatId,deliveries}) => [chatId, deliveries]), [
    ["other", [{deliveryId:"foreign", expectedRevision:10}]], ["other", [{deliveryId:"foreign", expectedRevision:10}]],
  ]);
  await page.evaluate(() => {
    Object.defineProperty(document, "hasFocus", { value: () => false });
    window.dispatchEvent(new Event("blur"));
  });
  assert.equal((await calls("show_background_goal_notification")).at(-1).body, en.goal.backgroundNotificationDenied);
  const kinds = await page.evaluate(() => [
    {status:"parked", blockedKind:"question"}, {status:"parked"}, {state:"blocked", blockedKind:"approval"},
    {state:"blocked", blockedKind:"question"}, {state:"completed"},
  ].map(window.notifyKind));
  assert.deepEqual(kinds, ["goal.backgroundNotificationParked", null, "goal.backgroundNotificationApproval",
    "goal.backgroundNotificationQuestion", null]);
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}

const localeNames = ["en-US", "ja-JP", "zh-CN", "zh-TW"];
const locales = localeNames.map((name) => [name, JSON.parse(read(`src/locales/${name}.json`))]);
const reference = flattenLocale(locales[0][1]);
for (const [name, locale] of locales) {
  const entries = flattenLocale(locale);
  assertLocaleKeysAndPlaceholders(name, entries, reference);
  for (const required of [
    "settings.backgroundGoalNotifications",
    "settings.backgroundGoalNotificationsDesc",
    "goal.backgroundCatchUp",
    "goal.backgroundDismiss",
    "goal.backgroundFailed",
    "goal.backgroundDenied",
    "goal.backgroundApproval",
    "goal.backgroundQuestion",
    "goal.backgroundPhaseLabel",
    "goal.backgroundPhaseWake",
    "goal.backgroundPhaseProjectLock",
    "goal.backgroundPhaseProviderCall",
    "goal.backgroundPhaseApply",
    "goal.backgroundPhaseDeliver",
    "goal.backgroundPhaseUnknown",
    "goal.backgroundFailureLabel",
    "goal.backgroundFailureAuthCredit",
    "goal.backgroundFailureSchemaPrivacy",
    "goal.backgroundFailureInvalidRequest",
    "goal.backgroundFailureNetwork",
    "goal.backgroundFailureRateLimit",
    "goal.backgroundFailureTimeout",
    "goal.backgroundFailureServer",
    "goal.backgroundFailureProviderUnavailable",
    "goal.backgroundFailurePermissionDenied",
    "goal.backgroundFailureCancelled",
    "goal.backgroundFailureLoopSuppressed",
    "goal.backgroundFailureApply",
    "goal.backgroundFailureTool",
    "goal.backgroundFailureContextCompaction",
    "goal.backgroundFailureNeedsInstruction",
    "goal.backgroundFailurePaused",
    "goal.backgroundFailureUnknown",
    "goal.backgroundCost",
    "goal.backgroundCostUnavailable",
    "goal.backgroundCostPricingNotConfigured",
    "goal.backgroundCostPricingIncomplete",
    "goal.backgroundCostPricingInvalid",
    "goal.backgroundCostUsageIncomplete",
    "goal.backgroundCostUsageBounded",
    "goal.backgroundCostUsageInconsistent",
    "goal.backgroundCostUnavailableUnknown",
    "goal.backgroundProviderWarningTitle",
    "goal.backgroundProviderWarningUnavailable",
    "goal.backgroundProviderWarningUnknown",
    "goal.backgroundProviderWarningEvidence",
    "goal.backgroundProviderWarningLastSeen",
    "goal.backgroundProviderUnknown",
    "goal.backgroundNotificationTitle",
    "goal.backgroundNotificationFailed",
    "goal.backgroundNotificationDenied",
    "goal.backgroundNotificationParked",
    "goal.backgroundNotificationApproval",
    "goal.backgroundNotificationQuestion",
  ]) {
    assert.ok(entries.get(required), `${name} missing ${required}`);
  }
}

console.log("background goal UI/backend notification contract: ok");
