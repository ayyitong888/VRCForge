import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { build } from "esbuild";
import { chromium } from "playwright";
import postcss from "postcss";
import tailwind from "tailwindcss";
import { en } from "./test_sidebar_project_navigation_ui.mjs";

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { createRoot } from "react-dom/client";
    import { flushSync } from "react-dom";
    import { initializeI18n } from "./src/i18n";
    import { SubAgentWorkspaceSurface } from "./src/components/subagents/sub-agent-workspace-surface";
    import { subAgentLifecycleItems, subAgentTimelineTaskId } from "./src/lib/chat-timeline-presentation";
    const root = createRoot(document.getElementById("root"));
    window.actions = [];
    window.projectLifecycle = task => subAgentLifecycleItems(task, "Delegate")
      .map(({type, event}) => ({type, id: subAgentTimelineTaskId(event), owner: event.sessionId,
        state: event.payload.status, summary: event.payload.summary, sequence: event.sequence}));
    initializeI18n().then(() => {
      window.show = (task, busy) => flushSync(() => root.render(<SubAgentWorkspaceSurface key={task.id}
        tasks={[task]} roles={[]} selected={task} busyTaskIds={new Set(busy ? [task.id] : [])}
        onClose={() => {}} onCancel={id => window.actions.push(["cancel", id])}
        onRetry={id => window.actions.push(["retry", id])}
        onMerge={(child, decision) => window.actions.push([decision, child.id])}
        onResume={async (id, text) => { window.actions.push(["resume", id, text]); return true; }} />));
    });
  ` }, bundle: true, write: false, jsx: "automatic",
});
const { css } = await postcss([tailwind]).process(await readFile("src/styles.css", "utf8"), { from: "src/styles.css" });
const browser = await chromium.launch({ channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge", headless: true });
try {
  const page = await browser.newPage({ viewport: { width: 600, height: 430 }, locale: "en-US" });
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.setDefaultTimeout(3500);
  await page.setContent('<div id="root" style="height:100vh"></div>');
  await page.addStyleTag({ content: css });
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  await page.waitForFunction(() => !!window.show);
  const show = (status, extra = {}, busy = false) => page.evaluate(
    ([task, busy]) => window.show(task, busy),
    [{ id: "task-" + status, role: "llm_worker", status, displayName: "Worker", task: "Inspect project", ...extra }, busy],
  );
  const label = en.subagent;
  const action = name => page.getByRole("button", { name, exact: true });
  const cancel = action(label.cancel), retry = action(label.retryAsNewTask);
  const adopt = action(label.mergeAdopt), dismiss = action(label.mergeDismiss);
  const none = async (...buttons) => {
    for (const button of buttons) assert.equal(await button.count(), 0, String(button));
  };
  await show("running");
  await none(retry, adopt, dismiss);
  await cancel.click();
  await show("cancelling");
  await none(cancel, retry, adopt, dismiss);
  await show("waiting_for_approval", {}, true);
  assert.ok(await cancel.isDisabled());
  await show("failed", { error: "Child operation failed" });
  await none(adopt, cancel);
  assert.ok(await dismiss.isVisible());
  await retry.click();
  await show("paused", { canResume: true });
  await none(cancel, adopt, retry);
  assert.ok(await dismiss.isVisible());
  await page.locator("[data-vrcforge-subagent-resume-question]").fill("  Inspect the next item  ");
  await action(label.resume).click();

  const report = { result: { summaryText: "An observation.\n".repeat(120) } };
  await show("completed", report, true);
  assert.ok(await adopt.isDisabled() && await dismiss.isDisabled());
  await show("completed", report);
  await none(retry, cancel);
  const scroller = page.locator("[data-vrcforge-subagent-conversation-scroll]");
  await scroller.waitFor();
  const actionBox = await adopt.boundingBox();
  const moved = await scroller.evaluate(el => {
    el.scrollTop = 0;
    el.scrollTop = el.scrollHeight;
    return el.scrollTop;
  });
  assert.ok(moved > 0, "the conversation scrolls independently");
  assert.ok(actionBox.y + actionBox.height <= 430);
  assert.deepEqual(await adopt.boundingBox(), actionBox, "actions stay in view when scrolling");
  await adopt.click();
  await dismiss.click();
  await show("completed", { ...report, parentContinuationStatus: "delivered" });
  await none(adopt, dismiss);
  await show("completed", { ...report, mergeDecision: "adopted" });
  await none(adopt, dismiss);
  await show("interrupted", { resultUnavailable: true });
  await page.getByText(label.resultUnavailable, { exact: true }).waitFor();
  await none(adopt, dismiss, retry);
  assert.deepEqual(await page.evaluate(() => window.actions), [
    ["cancel", "task-running"], ["retry", "task-failed"], ["resume", "task-paused", "Inspect the next item"],
    ["adopted", "task-completed"], ["dismissed", "task-completed"],
  ]);

  const events = await page.evaluate(() => window.projectLifecycle({
    id: "child-with-hyphens", parentSessionId: "parent", task: "Assigned", revision: 5, status: "cancelled",
    events: [
      { event: "cancel_requested", revision: 4 }, { event: "private", revision: 3 },
      { event: "started", revision: 2 }, { event: "created", revision: 1 },
    ],
  }));
  assert.deepEqual(events.map(({ sequence, state }) => [sequence, state]), [
    [1, "created"], [2, "started"], [4, "cancel_requested"], [5, "cancelled"],
  ]);
  assert.ok(events.every(event => event.id === "child-with-hyphens" && event.type === "timeline_event" && event.owner === "parent"));
  assert.equal(events[0].summary, "Assigned");
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
