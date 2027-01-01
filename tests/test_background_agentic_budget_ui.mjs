import assert from "node:assert/strict";
import { build } from "esbuild";
import { chromium } from "playwright";

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { createRoot } from "react-dom/client";
    import { mockIPC } from "@tauri-apps/api/mocks";
    import { initializeI18n } from "./src/i18n";
    import { useChatRunController } from "./src/features/chat/turns/use-chat-run-controller";
    const chats = Array.from({ length: 4 }, (_, index) => ({
      id: "owner-" + index, sessionId: "session-" + index, title: "Existing chat", projectPath: "",
      items: [{ id: "before", text: "Prior work", type: "user" }],
    }));
    const getChatById = id => chats.find(chat => chat.id === id);
    const updateChat = (id, change) => Object.assign(getChatById(id), change(getChatById(id)));
    const saved = [], errors = [], calls = [], releases = [];
    window.state = { chats, saved, errors, calls, releases, refreshes: 0 };
    mockIPC(async (cmd, { request }) => {
      calls.push({ cmd, request: structuredClone(request) });
      if (cmd === "record_agent_run_queued") return request.targetClientTurnId
        ? { ok: true, accepted: true, mode: "steer" }
        : { ok: true, accepted: true, mode: "followup", queueId: request.clientTurnId, sequence: 1 };
      if (cmd !== "send_agent_message") return { ok: true, items: [], questions: [] };
      const id = request.clientTurnId;
      if (window.offline) throw Error("Goal delivery was rejected");
      if (id.startsWith("hold-")) await new Promise(resolve => releases.push(resolve));
      return { ok: true, status: "completed", sessionId: request.sessionId, turnId: id, clientTurnId: id,
        startedAt: new Date().toISOString(), consumedSteerInputIds: id === "hold-plan" ? ["guide"] : [],
        goalDeliveryId: request.goalDeliveryId, plan: { reply: "Returned work", planner: "fixture" },
        timeline: [], ...window.response };
    });
    function Harness() {
      window.controller = useChatRunController({
        endpoint: "fixture", runtimeConnected: true, sessionId: chats[0].sessionId,
        activeRuntimeProjectPath: "", getChatById, ensureActiveChat: () => chats[0].id,
        updateChat, appendToChat: (id, item) => getChatById(id).items.push(item),
        touchChat: current => current, refresh: async () => {}, refreshRuntimeRuns: async () => {},
        refreshBackgroundGoals: () => window.state.refreshes++, handleRuntimeSessionFailure() {},
        setError: message => errors.push(message), reportChatSaveError: error => errors.push(error.message),
        readContextChat: async id => getChatById(id),
        persistChatsNow: async () => saved.push(structuredClone(chats)), chats,
      });
      return null;
    }
    window.runTurn = (id, index = 0, background = true) => {
      const owner = chats[index];
      const turn = { id, sessionId: owner.sessionId, text: "Continue " + id, provider: "fixture",
        model: "worker", attachments: [], planMode: false };
      if (!background) return window.controller.runTurnNow(owner.id, turn);
      return window.controller.runBackgroundTurn(owner.id, {
        ...turn, goalDelivery: { deliveryId: "delivery-" + id, agentItemId: "agent-" + id, userItemId: "input-" + id },
      });
    };
    initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Harness />));
  ` }, bundle: true, write: false, jsx: "automatic", define: { "import.meta.url": "location.href" },
});
const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage({ locale: "en-US" });
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.setDefaultTimeout(4500);
  await page.route("**/*", route => route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' }));
  await page.goto("https://fixture.test/");
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  await page.waitForFunction(() => !!window.controller);

  const unavailable = { backgroundGoalSkipped: true, status: "provider_unreachable", providerWarningKey: "offline" };
  const capacity = { backgroundGoalDeferred: true, status: "background_capacity" };
  for (const response of [unavailable, capacity, null]) {
    const state = await page.evaluate(async response => {
      const { chats, saved } = window.state;
      const owner = chats[0];
      const id = response?.status || "offline";
      window.offline = !response;
      window.response = response;
      owner.items.push({ type: "system_trigger", id: "input-" + id, clientTurnId: id },
        { type: "streaming", id: "stream-" + id, clientTurnId: id });
      const before = window.state.refreshes;
      const result = await window.runTurn(id);
      return { result, refreshed: window.state.refreshes > before, errors: window.state.errors,
        current: owner.items.map(item => item.id), stored: saved.at(-1)?.[0].items.map(item => item.id) };
    }, response);
    assert.deepEqual(state, { result: false, refreshed: true, errors: [], current: ["before"], stored: ["before"] });
  }
  for (const response of [{ ...unavailable, providerWarningKey: "" }, { ...capacity, goalDeliveryId: "unrelated" }]) {
    const items = await page.evaluate(async response => {
      window.offline = false;
      window.response = response;
      const id = "unmatched-" + response.status;
      await window.runTurn(id);
      return window.state.chats[0].items.slice(-2).map(item => item.type);
    }, response);
    assert.deepEqual(items, ["system_trigger", "agent"], "an unrelated receipt cannot suppress durable history");
  }

  await page.evaluate(() => {
    window.response = {};
    window.pending = Array.from({ length: 12 }, (_, i) => window.runTurn("hold-" + i, Math.floor(i / 4)));
  });
  await page.waitForFunction(() => window.state.releases.length === 12);
  assert.equal(await page.evaluate(() => window.controller.sending), false);
  assert.equal(await page.evaluate(() => window.runTurn("over-capacity", 3)), false);
  assert.equal(await page.evaluate(() => window.runTurn("interactive", 3, false)), true);
  const results = await page.evaluate(async () => {
    window.state.releases.splice(0).forEach(release => release());
    return Promise.all(window.pending);
  });
  assert.deepEqual(results, Array(12).fill(true));
  assert.equal(await page.evaluate(() => window.runTurn("after-release", 3)), true);
  const requests = await page.evaluate(() => window.state.calls.filter(({cmd}) => cmd === "send_agent_message").map(call => call.request));
  const interactive = requests.filter(request => !request.goalDeliveryId);
  assert.deepEqual(interactive.map(request => request.clientTurnId), ["interactive"]);
  assert.equal(interactive[0].maxAgenticTurns, undefined);
  for (const request of requests.filter(request => request.goalDeliveryId)) {
    assert.equal(request.maxAgenticTurns, 25);
    assert.equal(request.goalDeliveryId, "delivery-" + request.clientTurnId);
  }
  // A plan can only steer a plan. The same controller must still accept normal live guidance.
  await page.evaluate(() => {
    window.submit = (id, agentMode) => window.controller.submitTurn({
      id, text: id, chatId: "owner-0", sessionId: "session-0", attachments: [],
      provider: "fixture", model: "worker", agentMode, planMode: agentMode === "plan",
    });
    window.foreground = window.submit("hold-plan", "plan");
  });
  await page.waitForFunction(() => window.state.releases.length === 1);
  const queue = await page.evaluate(async () => {
    await window.submit("guide", "plan");
    await window.submit("execute", "execute");
    return window.state.calls.filter(call => call.cmd === "record_agent_run_queued")
      .map(({request}) => [request.clientTurnId, request.agentMode, request.targetClientTurnId]);
  });
  assert.deepEqual(queue, [["guide", "plan", "hold-plan"], ["execute", "execute", undefined]]);
  await page.evaluate(async () => { window.state.releases.pop()(); await window.foreground; });
  const sent = await page.evaluate(() => window.state.calls.filter(entry => entry.cmd === "send_agent_message").map(entry => entry.request.clientTurnId));
  assert.equal(sent.includes("guide"), false, "a consumed steer cannot be replayed as a fresh message");
  assert.equal(sent.filter(id => id === "execute").length, 1);
  assert.deepEqual(await page.evaluate(() => window.state.errors), []);
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
