import assert from "node:assert/strict";
import { build } from "esbuild";
import { chromium } from "playwright";
import en from "../src/locales/en-US.json" with { type: "json" };

const fixture = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { createRoot } from "react-dom/client";
    import i18n from "i18next";
    import { initReactI18next } from "react-i18next";
    import en from "./src/locales/en-US.json";
    import { MemoryReviewSettings } from "./src/components/settings/memory-review-settings";
    i18n.use(initReactI18next).init({ lng: "en", resources: { en: { translation: en } } });
    const root = createRoot(document.getElementById("root"));
    window.selectProject = path => root.render(
      <MemoryReviewSettings endpoint="" runtimeConnected selectedProjectPath={path} />
    );
  ` },
  bundle: true, write: false, platform: "browser", jsx: "automatic",
});
const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  const source = {
    candidateId: "experience:mem_1:12:34+00", memoryId: "mem_1", action: "confirm_global",
    targetScope: "user", proposedText: "Keep  the original\nline breaks.", shared: false,
  };
  const writes = [];
  const review = {
    crossSessionEnabled: true, memoryEnabled: true, scope: "user", projectRoot: "",
    revision: 3, candidates: [], lastRun: { runId: "run" }, runStatus: { state: "scanning" },
  };
  await page.exposeFunction("invoke", (command, { request }) => {
    if (command === "fetch_agent_memory_review") return {
      ...review, requestedProjectRoot: request.projectRoot,
      crossProjectExperiences: request.projectRoot === "Project A" ? [{ ...source, shared: writes.length > 0 }] : [],
    };
    if (command === "cancel_agent_memory_review") {
      review.runStatus.state = "cancelled";
      return review;
    }
    writes.push({ command, request });
    return { ok: true, scope: "user", memoryId: "copy", derivedFrom: { memoryId: source.memoryId } };
  });
  await page.setContent('<div id="root"></div>');
  await page.evaluate(() => { window.__TAURI_INTERNALS__ = { invoke: window.invoke }; });
  await page.addScriptTag({ content: fixture.outputFiles[0].text });
  await page.evaluate(() => window.selectProject("Project A"));
  await page.getByRole("switch").first().and(page.locator(":enabled")).waitFor();
  assert.equal(await page.getByRole("switch").count(), 2);
  await page.getByText(source.proposedText, { exact: true }).waitFor();
  assert.deepEqual(writes, []);
  const labels = en.settings;
  await page.getByRole("button", { name: labels.memoryReviewCancelRun }).click();
  await page.getByRole("button", { name: labels.memoryReviewRun, exact: true }).waitFor();
  await page.getByRole("button", { name: labels.memoryShareConfirm }).click();
  await page.getByText(labels.memoryShareEnabled, { exact: true }).waitFor();
  assert.equal(writes.length, 1);
  assert.equal(writes[0].command, "mutate_agent_memory_review_candidate");
  const { id, action, body } = writes[0].request;
  assert.deepEqual({ id, action, body }, {
    id: source.candidateId, action: "confirm_global",
    body: { projectRoot: "Project A", editedText: source.proposedText },
  });
  await page.evaluate(() => window.selectProject("Project B"));
  await page.getByText(source.proposedText, { exact: true }).waitFor({ state: "detached" });
  assert.equal(writes.length, 1);
} finally {
  await browser.close();
}
