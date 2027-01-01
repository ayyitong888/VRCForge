import assert from "node:assert/strict";
import { build } from "esbuild";
import { chromium } from "playwright";

const fixture = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { createRoot } from "react-dom/client";
    import { initializeI18n, setLocale } from "./src/i18n";
    import { useCheckpointViews } from "./src/features/checkpoints/use-checkpoint-views";
    await initializeI18n();
    await setLocale("en-US");
    const noop = () => {};
    function Workspace() {
      const { renderCheckpointWorkspace } = useCheckpointViews({
        developerOptionsEnabled: true, activeView: "checkpoints", runtimeConnected: true,
        endpoint: location.origin, activeProjectPath: "E:/Projects/Fixture", setActiveView: noop,
        refresh: noop, setError: error => { if (error) throw Error(error); },
      });
      return renderCheckpointWorkspace({ canCreateAdjustment: false, onManageStorage: noop });
    }
    createRoot(document.getElementById("root")).render(<Workspace />);
  ` },
  bundle: true, write: false, platform: "browser", format: "esm", jsx: "automatic", target: "es2022",
});

const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", error => { errors.push(error.message); console.error(error); });
  const checkpoint = { id: "archive-id", ok: true, projectRoot: "E:/Projects/Fixture", archiveFiles: ["Assets/Coat.mat"] };
  const adjustment = { id: "face/a", kind: "face", label: "Smile variant" };
  const recovery = { id: "unfinished", operationLabel: "Interrupted material", checkpointId: checkpoint.id, status: "partial" };
  const posts = [];
  const preview = Promise.withResolvers();
  let deferredAdjustment;
  let interrupted = [];
  await page.route("**/*", route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== "https://checkpoint.test") return route.abort();
    if (url.pathname === "/") return route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
    const path = url.pathname;
    if (request.method() === "POST") posts.push(path);
    if (path === "/api/app/checkpoints") return route.fulfill({ json: { ok: true, checkpoints: [checkpoint] } });
    if (path === "/api/app/adjustment-checkpoints") return route.fulfill({ json: { ok: true, checkpoints: [adjustment] } });
    if (path === "/api/app/recoveries") return route.fulfill({ json: { ok: true, recoveries: interrupted } });
    if (path === "/api/app/checkpoints/archive-id/preview") {
      return preview.promise.then(() => route.fulfill({ json: { ok: true, checkpoint } }));
    }
    if (path === "/api/app/adjustment-checkpoints/face%2Fa/preview") {
      const send = () => route.fulfill({ json: { ok: true, checkpoint, adjustmentCheckpoint: adjustment } });
      return deferredAdjustment ? deferredAdjustment.promise.then(send) : send();
    }
    if (path === "/api/app/recoveries/unfinished/preview") {
      return route.fulfill({ json: { ok: true, recovery, checkpointPreview: { ok: true, checkpoint } } });
    }
    if (path === "/api/app/adjustment-checkpoints/face%2Fa/apply") return route.fulfill({ json: { status: "pending_approval" } });
    errors.push(path);
    return route.abort();
  });
  await page.goto("https://checkpoint.test");
  await page.addScriptTag({ type: "module", content: fixture.outputFiles[0].text });
  const list = page.locator("[data-vrcforge-checkpoint-list]");
  const row = list.getByRole("button", { name: /Coat[.]mat/ });
  const details = page.locator("[data-vrcforge-checkpoint-detail]");
  const recoveries = page.locator("[data-vrcforge-interrupted-writes]");
  const refresh = list.getByRole("button", { name: "Refresh" });
  await row.waitFor();
  assert.ok(!(await row.innerText()).includes(checkpoint.id));
  assert.ok(!(await page.locator("#root").innerText()).includes(checkpoint.projectRoot));
  assert.equal(await recoveries.count(), 0);
  const timeline = page.locator("summary").filter({ hasText: "Adjustment Timeline" });
  const variant = page.getByRole("button", { name: adjustment.label });
  assert.equal(await variant.isVisible(), false);
  await timeline.click();
  await variant.waitFor();
  await timeline.click();
  assert.equal(await variant.isVisible(), false);
  await timeline.click();

  async function releaseReply(request, deferred) {
    const received = page.waitForEvent("requestfinished", response => response === request);
    deferred.resolve();
    await received;
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  }
  // First the checkpoint is slow, then the adjustment is slow. Follow the last click in both directions.
  const [pending] = await Promise.all([page.waitForRequest("**/archive-id/preview"), row.click()]);
  await variant.click();
  await details.getByText("Adjustment Preview").waitFor();
  await releaseReply(pending, preview);
  assert.ok(await details.getByText("Adjustment Preview").isVisible(), "a late reply must not replace the latest selection");
  await details.getByRole("button", { name: "Apply", exact: true }).click();
  await details.getByText("Apply approval is pending.").waitFor();

  interrupted = [recovery];
  await refresh.click();
  await recoveries.getByRole("button", { name: "Preview Restore" }).click();
  await details.getByRole("heading", { name: "Recovery Preview" }).waitFor();
  assert.equal(await details.count(), 1);
  await row.click();
  await details.getByRole("heading", { name: /Coat[.]mat/ }).waitFor();
  assert.equal(await row.getAttribute("aria-pressed"), "true");
  assert.equal(await details.count(), 1);
  await variant.click();
  await details.getByText("Adjustment Preview").waitFor();
  assert.equal(await row.getAttribute("aria-pressed"), "false");
  assert.equal(await details.count(), 1);
  deferredAdjustment = Promise.withResolvers();
  const [slow] = await Promise.all([page.waitForRequest("**/face%2Fa/preview"), variant.click()]);
  await row.click();
  await details.getByRole("heading", { name: /Coat[.]mat/ }).waitFor();
  await releaseReply(slow, deferredAdjustment);
  assert.ok(await details.getByRole("heading", { name: /Coat[.]mat/ }).isVisible());
  assert.deepEqual(posts.filter(path => !path.endsWith("/preview")), ["/api/app/adjustment-checkpoints/face%2Fa/apply"]);
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
