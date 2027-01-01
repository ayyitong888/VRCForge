import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { build } from "esbuild";
import { chromium } from "playwright";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const [theme, bundle] = await Promise.all([
  readFile("src/theme.css", "utf8"),
  build({
    stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
      import { useState } from "react";
      import { createRoot } from "react-dom/client";
      import i18n from "i18next";
      import { initReactI18next } from "react-i18next";
      import en from "./src/locales/en-US.json";
      import { RightRuntimeSidebar } from "./src/features/runtime/runtime-sidebar";
      const noop = () => {};
      function Fixture() {
        const [{ stage, unity }, setScene] = useState({ stage: "empty", unity: false });
        window.showRail = (stage, unity = false) => setScene({ stage, unity });
        const active = stage !== "empty";
        return <RightRuntimeSidebar runtimeConnected projectWorkspace workspaceProjectLabel="Fixture"
          workspaceProjectType={unity ? "unity" : "general"}
          authorizationStatus={{}} approvalsLoaded={true} pendingApprovals={active ? 1 : 0}
          pendingItems={stage === "active" ? [{
            id: "approval", kind: "approval", title: "Review update", chatTitle: "Fixture conversation", onOpen: noop,
          }] : []}
          agentProgress={active ? [
            { progressId: "todo-1", status: "completed", title: "Inspect scene" },
            { progressId: "todo-2", status: "in_progress", title: "Review scene" },
          ] : []}
          activeDesktopActions={active ? [{ actionId: "step", status: "running", appConsent: "Target editor", action: "Open scene" }] : []}
          workspaceSummary={active ? { status: "changed", fileCount: 2, branch: "main", files: [
            { status: "M", path: "scene.txt" }, { status: "??", path: "output.txt" },
          ] } : null}
          userAttachmentSources={active ? [
            { id: "first", name: "scene.png", size: 1000, type: "image/png", messageId: "message",
              attachment: { type: "image/png", dataUrl: "data:image/png;base64,fixture" } },
            { id: "second", name: "notes.txt", size: 1000, type: "text/plain" },
          ] : []}
          onLocateUserAttachmentSource={() => { window.located = true; }}
          onOpenUserAttachmentSource={() => { window.previewed = true; }}
          localizeHealthMessage={message => message || ""}
          refreshUnityStatus={noop} onOpenPendingApprovals={() => { window.approvalsOpened = true; }} />;
      }
      i18n.use(initReactI18next).init({ lng: "en-US", resources: { "en-US": { translation: en } } })
        .then(() => createRoot(document.getElementById("root")).render(<Fixture />));
    ` },
    write: false, bundle: true, format: "iife", jsx: "automatic",
  }),
]);
const { css } = await postcss([tailwindcss]).process(theme + "\n@tailwind base; @tailwind utilities;", { from: "src/styles.css" });
const labels = JSON.parse(await readFile("src/locales/en-US.json", "utf8")).workspace;
const browser = await chromium.launch({ channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge", headless: true });
try {
  const page = await browser.newPage({ viewport: { width: 320, height: 850 }, reducedMotion: "reduce" });
  page.setDefaultTimeout(5000);
  await page.route("http://rail.test/", route => route.fulfill({
    contentType: "text/html", body: `<!doctype html><style>${css}</style><div id="root"></div>`,
  }));
  await page.goto("http://rail.test/");
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  const show = (stage, unity = false) => page.evaluate(args => window.showRail(...args), [stage, unity]);
  const section = name => page.getByRole("region", { name, exact: true });
  const header = card => card.locator("h2 button");
  const count = card => card.locator("[data-runtime-section-count]");
  const content = card => card.locator(":scope > [id]");
  const pending = section(labels.runtimePendingItems);
  const todo = section(labels.progress);
  const desktop = section(labels.desktopActions);
  assert.equal(await page.locator("[data-vrcforge-runtime-activity-panel]").count(), 0);
  for (const card of [pending, todo, desktop]) {
    await card.waitFor();
    assert.equal(await header(card).getAttribute("aria-expanded"), "false");
    assert.equal(await count(card).textContent(), "0");
    assert.equal(await content(card).isVisible(), false);
  }
  assert.equal(await section(labels.sources).count(), 0);
  await header(section("Fixture")).click();
  await section("Fixture").getByText(labels.noWorkspaceSummary).waitFor();
  await show("active");
  assert.equal(await page.locator("[data-vrcforge-runtime-activity-panel]").count(), 0);
  await pending.getByText("Review update").waitFor();
  assert.equal(await page.locator('[data-vrcforge-status="approval"]').count(), 1);
  assert.equal(await count(todo).textContent(), "1/2");
  assert.equal(await count(desktop).textContent(), "1");
  await desktop.getByText("Target editor").waitFor();
  for (const card of [pending, todo, desktop]) assert.equal(await header(card).getAttribute("aria-expanded"), "true");

  const primaryColors = [];
  for (const palette of ["default", "sakura", "forest", "violet", "sunset"]) {
    await page.evaluate(palette => { document.documentElement.dataset.vrcforgePalette = palette; }, palette);
    primaryColors.push(await pending.evaluate(element => getComputedStyle(element).borderTopColor));
    assert.match(await pending.evaluate(element => getComputedStyle(element).backgroundColor), /0\.03\)$/);
  }
  assert.equal(new Set(primaryColors).size, 5, "the pending card follows each theme accent");
  assert.match(await count(pending).getAttribute("class"), /rounded-full.*bg-primary\/15/);
  const source = section(labels.sources);
  await source.getByText("scene.png").waitFor();
  assert.equal(await source.locator('[data-vrcforge-user-attachment-source="second"] button').count(), 0);
  await source.getByRole("button", { name: labels.locateAttachment }).click();
  await source.getByRole("button", { name: labels.openAttachment }).click();
  assert.equal(await page.evaluate(() => window.located && window.previewed), true);
  assert.match(await source.getByText("image/png", { exact: false }).textContent(), / · image\/png/);
  for (const selector of ["[data-vrcforge-user-attachment-source]", "[data-vrcforge-project-desktop-actions] > div > div"]) {
    const rows = page.locator(selector);
    assert.ok(await rows.count());
    assert.equal(await rows.evaluateAll(elements => elements.every(el => getComputedStyle(el).borderRadius === "0px")), true);
  }
  await header(todo).click();
  await show("empty");
  await show("fallback");
  const approval = pending.locator('[data-vrcforge-status="approval"]');
  await approval.click();
  assert.equal(await page.evaluate(() => window.approvalsOpened), true);
  assert.equal(await header(todo).getAttribute("aria-expanded"), "false", "a manual fold survives new progress");
  assert.equal(await header(desktop).getAttribute("aria-expanded"), "true", "the Todo override does not pin Desktop operations");
  await show("active", true);
  await section(labels.todo).getByText("Review scene").waitFor();
  await desktop.getByText("Open scene").waitFor();
  console.log("PASS Style B cards, theme accent, actionable approvals and attachments, zero states, Todo ratio, and per-branch folds");
} finally {
  await browser.close();
}
