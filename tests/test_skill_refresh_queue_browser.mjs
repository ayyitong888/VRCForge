import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { build } from "esbuild";
import { chromium } from "playwright";

// Replay timer ticks while the first registry read is still outstanding.
const trace = process.env.VRCFORGE_SKILL_QUEUE_TRACE;
const requests = trace ? Number((await readFile(trace, "utf8")).match(/skills_requests=\s*(\d+)/)[1]) : 37;
const { outputFiles } = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { useSkillsWorkspaceController } from "./src/features/skills/use-skills-workspace-controller";
    function Skills() {
      useSkillsWorkspaceController({ runtimeConnected: true, endpoint: "local", isSkillsActive: true, bootstrapSkills: [] });
      return null;
    }
    createRoot(document.getElementById("root")).render(<Skills />);
  ` },
  bundle: true, write: false, platform: "browser", format: "iife",
});
const browser = await chromium.launch({ channel: "msedge" });
try {
  const page = await browser.newPage();
  await page.setContent('<div id="root"></div>');
  await page.evaluate(() => {
    window.calls = 0;
    window.setInterval = callback => { window.tick = callback; return 1; };
    window.__TAURI_INTERNALS__ = { invoke: command => {
      if (command !== "fetch_skills") throw new Error(command);
      window.calls++;
      return new Promise((resolve, reject) => {
        window.finish = () => resolve({ skills: [], count: 0 });
        window.fail = () => reject(new Error("registry unavailable"));
      });
    }};
  });
  await page.addScriptTag({ content: outputFiles[0].text });
  await page.waitForFunction(() => window.calls === 1);
  const count = await page.evaluate(total => {
    for (let i = 1; i < total; i++) window.tick();
    return window.calls;
  }, requests);
  assert.equal(count, 1, "timer ticks must share the pending read");
  for (const [finish, expected] of [["finish", 2], ["fail", 3]]) {
    await page.evaluate(method => window[method](), finish);
    await page.evaluate(() => window.tick());
    assert.equal(await page.evaluate(() => window.calls), expected);
  }
  console.log(`PASS: ${requests} refreshes produce one pending request and retry after success or failure`);
} finally {
  await browser.close();
}
