import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { history, openWorkspace, unity } from "./test_sidebar_project_navigation_ui.mjs";
import { build } from "esbuild";

// Test real request construction for both browser and Tauri routes.
const bundle = await build({ entryPoints: ["src/lib/api/agent-runtime.ts"], bundle: true, write: false, format: "esm", platform: "node" });
const api = await import(`data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString("base64")}`);
const originalFetch = globalThis.fetch;
globalThis.window = { setTimeout, clearTimeout };
const requests = [];
globalThis.fetch = async (_url, init) => { requests.push(JSON.parse(init.body)); return new Response('{"ok":true}'); };
await api.sendAgentMessage("http://fixture.invalid", "read", "s1");
await api.sendAgentMessage("http://fixture.invalid", "plan", "s2", [], undefined, { planMode: true });
assert.deepEqual(requests.map((request) => request.planMode), [false, true]);
const queuedRoute = {clientTurnId: "queued-orchestrator", agentMode: "orchestrator", thinkingLevel: "low", subAgentRoute: {model: "worker"}};
await api.recordAgentRunQueued("http://fixture.invalid", queuedRoute);
assert.deepEqual(requests.at(-1), queuedRoute);
window.__TAURI_INTERNALS__ = { invoke: async (command, args) => { requests.push({ command, ...args.request }); return { ok: true }; } };
await api.sendAgentMessage("http://fixture.invalid", "plan", "s3", [], undefined, { planMode: true });
assert.equal(requests.at(-1).command, "send_agent_message");
assert.equal(requests.at(-1).planMode, true);
await api.recordAgentRunQueued("http://fixture.invalid", { clientTurnId: "queued", planMode: true });
assert.equal(requests.at(-1).planMode, true);
await api.recordAgentRunQueued("http://fixture.invalid", queuedRoute);
assert.deepEqual(requests.at(-1), {command: "record_agent_run_queued", ...queuedRoute, timeoutMs: 30000});

globalThis.fetch = originalFetch;
delete globalThis.window;
const submitBundle = await build({ entryPoints: ["src/features/chat/turns/submit-composer-turn.ts"], bundle: true, write: false, format: "esm", platform: "node" });
const { submitComposerTurn } = await import("data:text/javascript;base64," + Buffer.from(submitBundle.outputFiles[0].text).toString("base64"));
const selectedRoute = {provider: "fixture", model: "worker", thinkingLevel: "high"};
for (const agentMode of ["execute", "orchestrator", "plan"]) {
  let sent;
  await submitComposerTurn({ ownerChatId: "chat", owner: {agentMode, subAgentRoute: selectedRoute}, thinkingLevel: "low", message: "inspect", deliveryMode: "queue" }, {
    submitTurn: async turn => { sent = turn; return "started"; },
    getChatById: () => undefined, finishSubmission: () => {}, reportFailure: error => { throw error; },
  });
  assert.deepEqual(sent.subAgentRoute, agentMode === "orchestrator" ? selectedRoute : undefined);
  assert.equal(sent.thinkingLevel, agentMode === "orchestrator" ? "low" : undefined);
}

// The controller's same-mode steer and mode-change queue paths run in test_background_agentic_budget_ui.mjs.
const replayBundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { createRoot } from "react-dom/client";
    import { initializeI18n } from "./src/i18n";
    import { useMessageEdit } from "./src/hooks/use-message-edit";
    import { normalizeStoredChatSnapshot } from "./src/features/chat/history/stored-chat";
    let owner;
    window.sent = [];
    window.errors = [];
    function Editor() {
      window.editor = useMessageEdit({
        activeChatId: owner.id, sending: false, compacting: false, hasQueue: false, runtimeRuns: [], subAgentTasks: [],
        providerSnapshot: { provider: "fixture", model: "new-main", thinkingLevel: "high" },
        getChatById: () => owner, readContextChat: async () => owner, isChatRunActive: () => false,
        hasUnresolvedRuntimeState: () => false, validateMessageAttachmentCounts: () => true,
        runTurnNow: async (id, turn, options) => { window.sent.push({id, turn, sessionId: options.sessionId}); return true; },
        setRuntimeNotice() {}, setError: text => window.errors.push(text), actionErrorMessage: (_, error) => error.message,
      });
      return null;
    }
    initializeI18n().then(() => {
      const root = createRoot(document.body.appendChild(document.createElement("div")));
      window.restore = chat => {
        owner = normalizeStoredChatSnapshot([chat]).chats[0];
        window.sent = [];
        root.render(<Editor key={owner.id}/>);
        return owner.planMode;
      };
    });
  ` }, bundle: true, jsx: "automatic", write: false, define: { "import.meta.url": "location.href" },
});
const fixture = await createStartupBrowserFixture();
try {
  const first = history("plan", unity, { planMode: true });
  const second = history("other", unity, { agentMode: "execute" });
  const { page, errors } = await openWorkspace(fixture.openStartup, {
    chats: [first, second], selectedProjectPath: unity.path,
  });
  const mode = page.locator("[data-composer-agent-mode-trigger]");
  const choose = async value => {
    await mode.click();
    const options = page.locator("[data-composer-agent-mode-option]");
    assert.deepEqual(await options.evaluateAll(items => items.map(item => item.dataset.composerAgentModeOption)),
      ["execute", "plan", "orchestrator"]);
    await page.locator('[data-composer-agent-mode-option="' + value + '"]').click();
    await page.locator('[data-composer-agent-mode-trigger][data-agent-mode="' + value + '"]').waitFor();
  };
  await page.locator('[data-vrcforge-chat-id="plan"]').click();
  await page.getByText(first.items[0].text).first().waitFor();
  assert.equal(await mode.getAttribute("data-agent-mode"), "plan");
  await choose("orchestrator");
  await page.locator('[data-vrcforge-chat-id="other"]').click();
  await page.getByText(second.items[0].text).first().waitFor();
  assert.equal(await mode.getAttribute("data-agent-mode"), "execute");
  await choose("plan");
  await page.locator('[data-vrcforge-chat-id="plan"]').click();
  await page.getByText(first.items[0].text).first().waitFor();
  assert.equal(await mode.getAttribute("data-agent-mode"), "orchestrator");
  assert.deepEqual(errors, []);

  const replay = page;
  replay.setDefaultTimeout(4500);
  await replay.route("**/*", route => route.fulfill({ contentType: "text/html", body: "<body></body>" }));
  await replay.goto("https://fixture.test/");
  await replay.addScriptTag({ content: replayBundle.outputFiles[0].text });
  await replay.waitForFunction(() => !!window.restore);
  let sequence = 0;
  for (const [planMode, agentMode, sourceRoute] of [
    [true], [false], [undefined], [false, "execute", {model: "original-worker"}],
    [false, "orchestrator", {model: "original-worker"}], [false, "orchestrator"],
  ]) {
    const plannerRoute = {provider: "fixture", model: "original-planner", thinkingLevel: "low"};
    const chat = history("retry-" + sequence++, unity, { agentMode: "execute", planMode: !planMode,
      subAgentRoute: { model: "new-worker" }, items: [
        { id: "u", type: "user", text: "original", planMode, agentMode, plannerRoute, subAgentRoute: sourceRoute },
      ] });
    assert.equal(await replay.evaluate(chat => {
      window.editor = null;
      return window.restore(chat);
    }, chat), !planMode);
    await replay.waitForFunction(() => !!window.editor);
    await replay.evaluate(() => window.editor.retryConversationItem("u"));
    await replay.evaluate(() => window.editor.editConversationMessage("u"));
    await replay.waitForFunction(() => window.editor.editingMessage?.draftText === "original");
    await replay.evaluate(() => window.editor.updateEditingMessageText("edited"));
    await replay.waitForFunction(() => window.editor.editingMessage?.draftText === "edited");
    await replay.evaluate(() => window.editor.saveMessageEdit());
    const sent = await replay.evaluate(() => window.sent);
    assert.deepEqual(await replay.evaluate(() => window.errors), []);
    assert.deepEqual(sent.map(({turn}) => turn.text), ["original", "edited"]);
    for (const {id, turn, sessionId} of sent) {
      assert.equal(id, chat.id);
      assert.equal(sessionId, chat.sessionId);
      assert.equal(turn.planMode, planMode === true);
      assert.equal(turn.agentMode, agentMode || (planMode ? "plan" : "execute"));
      assert.equal(turn.model, agentMode === "orchestrator" ? plannerRoute.model : "new-main");
      assert.equal(turn.thinkingLevel, agentMode === "orchestrator" ? plannerRoute.thinkingLevel : "high");
      assert.deepEqual(turn.subAgentRoute, sourceRoute);
    }
  }
} finally {
  await fixture.close();
}
const modeBundle = await build({ entryPoints: ["src/components/chat/composer-options.ts"], bundle: true, write: false, format: "esm", platform: "node" });
const { composerModes } = await import("data:text/javascript;base64," + Buffer.from(modeBundle.outputFiles[0].text).toString("base64"));
const changes = [];
const first = composerModes({ planMode: true }, patch => changes.push(patch));
const second = composerModes({ agentMode: "orchestrator" }, patch => changes.push(patch));
assert.equal(first.planMode, true);
assert.equal(second.planMode, false);
assert.equal(second.agentMode, "orchestrator");
first.onAgentModeChange("orchestrator");
second.onPlanModeChange(true);
second.onSubAgentRouteChange(undefined);
assert.deepEqual(changes, [
  { agentMode: "orchestrator", planMode: false },
  { agentMode: "plan", planMode: true },
  { subAgentRoute: undefined },
]);
for (const locale of ["en-US", "zh-CN", "zh-TW", "ja-JP"]) {
  const strings = JSON.parse(readFileSync(`src/locales/${locale}.json`, "utf8")).composerAction;
  for (const key of ["plan", "planDesc", "planEnabledDesc", "planDisable", "planPlaceholder"]) assert.ok(strings[key]);
}
console.log("explicit plan UI, mode isolation, retry, queue, and HTTP/IPC requests: passed");
