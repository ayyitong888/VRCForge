import assert from "node:assert/strict";
import { build } from "esbuild";
import { chromium } from "playwright";

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { createRoot } from "react-dom/client";
    import { mockIPC } from "@tauri-apps/api/mocks";
    import { initializeI18n } from "./src/i18n";
    import { useSubAgentTasks } from "./src/features/subagents/use-sub-agent-tasks";
    import { parseApprovalNotificationAction, showApprovalNotification } from "./src/lib/approval-notifications";
    const tasks = [
      { id: "active", status: "running" },
      { id: "report", status: "completed" },
      { id: "other", status: "paused" },
    ].map(task => ({ ...task, role: "llm_worker", task: task.id, revision: 2, parentChatId: "owner" }));
    window.calls = [];
    window.release = null;
    let pendingRead;
    mockIPC(async (cmd, { request }) => {
      window.calls.push([cmd, request]);
      if (cmd === "fetch_sub_agents") return { ok: true, tasks: structuredClone(tasks), roles: [] };
      if (cmd === "show_approval_notification") return;
      const task = tasks.find(item => item.id === request.id);
      if (cmd === "fetch_sub_agent") {
        if (pendingRead === task.id) {
          pendingRead = null;
          await new Promise(resolve => { window.release = resolve; });
        }
        return { ok: true, task: structuredClone(task) };
      }
      if (cmd === "cancel_sub_agent" || cmd === "merge_sub_agent") {
        if (cmd === "cancel_sub_agent") task.status = "cancelled";
        else task.mergeDecision = request.body.decision;
        task.revision++;
        pendingRead = task.id;
        return { ok: true, task: structuredClone(task) };
      }
      throw Error("Unexpected IPC: " + cmd);
    });
    function Owner() {
      window.owner = useSubAgentTasks({
        endpoint: "fixture", runtimeConnected: true, isCurrentEndpoint: endpoint => endpoint === "fixture",
        subAgentParentChatId: "owner", loadedChatCount: 1, initialSubAgentTask: null,
        loadChatOwner: async id => ({ id }), deliver: async () => undefined, setActiveView() {},
        setSelectedSubAgentPanelOpen: open => { window.panelOpen = open; },
        setError: message => { if (message) throw Error(message); },
      });
      return <output>{window.owner.sidebar.selected?.id}</output>;
    }
    window.activation = action => parseApprovalNotificationAction({ approvalId: "approval", action });
    window.notify = () => showApprovalNotification({ id: "approval" }, "Approval requested", "Open details");
    initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Owner />));
  ` }, bundle: true, write: false, jsx: "automatic", define: { "import.meta.url": "location.href" },
});
const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage({ locale: "en-US" });
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.setDefaultTimeout(4500);
  await page.route("**/*", route => route.fulfill({contentType:"text/html",body:'<div id="root"></div>'}));
  await page.goto("https://fixture.test/");
  await page.evaluate(() => { window.Audio = class { play() { return Promise.reject(Error("No playback")); } }; });
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  await page.waitForFunction(() => window.owner?.sidebar.tasks.length === 3);
  const select = async id => {
    await page.evaluate(id => window.owner.inspectSubAgentTask(id), id);
    await page.waitForFunction(id => document.querySelector("output").textContent === id, id);
    assert.ok(await page.evaluate(() => window.panelOpen));
  };
  for (const id of ["active", "report"]) {
    await select(id);
    await page.evaluate(id => {
      const { onCancel, onMerge, selected } = window.owner.sidebar;
      const operation = () => id === "active" ? onCancel(id) : onMerge(selected, "adopted");
      window.release = null;
      window.finished = Promise.all([operation(), operation()]);
    }, id);
    await page.waitForFunction(id => !!window.release && window.owner.sidebar.busyTaskIds.has(id), id);
    await select("other");
    await page.evaluate(async () => { window.release(); await window.finished; });
    await page.waitForFunction(() => window.owner.sidebar.busyTaskIds.size === 0);
    assert.equal(await page.locator("output").textContent(), "other", "an old detail response cannot reclaim the current selection");
  }
  const changes = await page.evaluate(() => window.calls.filter(([cmd]) => !cmd.startsWith("fetch_")));
  assert.deepEqual(changes.map(([cmd, request]) => [cmd, request.id, request.body]), [
    ["cancel_sub_agent", "active", {}],
    ["merge_sub_agent", "report", { decision: "adopted", chatId: "owner", expectedRevision: 2 }],
  ]);
  assert.deepEqual(await page.evaluate(() => ["open", "approve", "dismiss", "merge"].map(window.activation)),
    [{ approvalId: "approval", action: "open" }, null, null, null]);
  await page.evaluate(() => window.notify());
  assert.deepEqual(await page.evaluate(() => window.calls.filter(([cmd]) => cmd.startsWith("show_"))), [
    ["show_approval_notification", { approvalId: "approval", title: "Approval requested", body: "Open details", silent: false }],
  ]);
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
