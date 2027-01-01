import assert from "node:assert/strict";
import { build } from "esbuild";
import { chromium } from "playwright";

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { createRoot } from "react-dom/client";
    import { useState } from "react";
    import { useSettingsWorkspaceController } from "./src/hooks/use-settings-workspace-controller";

    function Fixture() {
      const [project, setProject] = useState("first");
      const [error, setError] = useState("");
      const { openSettings, connectors, diagnostics, instructions } = useSettingsWorkspaceController({
        endpoint: location.origin, runtimeConnected: true, activeProjectPath: project,
        setActiveView() {}, setError,
      });
      return <main>
        <button onClick={() => void openSettings()}>Open</button>
        <button onClick={() => setProject(project + "-next")}>Change project</button>
        <output aria-label="notes">{instructions.agentNotes}</output>
        <output aria-label="archive" aria-busy={connectors.loadingConnectors}>{connectors.connectorStatus?.gateway?.name}</output>
        <output aria-label="diagnostics">{diagnostics.diagnosticsStatus?.logLevel}</output>
        <div role="alert">{error}</div>
      </main>;
    }
    createRoot(document.getElementById("root")).render(<Fixture />);
  ` },
  bundle: true, write: false, jsx: "automatic",
});

const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  await page.route("**/*", route => route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' }));
  await page.goto("http://settings.test/");
  // Resolve actual requests in an adversarial order, including a project change
  // at the same endpoint. No backend, credentials or UI internals are involved.
  await page.evaluate(() => {
    window.pending = [];
    window.fetch = (url, init) => new Promise(resolve => {
      const request = new Request(url, init);
      window.pending.push({ method: request.method, url: request.url, resolve });
    });
  });
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  const open = page.getByRole("button", { name: "Open" });
  const change = page.getByRole("button", { name: "Change project" });
  const archive = page.getByLabel("archive");
  const batch = async (index) => {
    await page.waitForFunction(count => window.pending.length >= count, (index + 1) * 3);
    const calls = await page.evaluate(i => window.pending.slice(i * 3).map(({ method, url }) => method + " " + new URL(url).pathname), index);
    assert.deepEqual(calls.sort(), ["GET /api/app/agent-notes", "GET /api/app/diagnostics", "GET /api/app/external-agent/connectors"]);
  };
  const answer = (index, name) => page.evaluate(async ([i, value]) => {
    for (const request of window.pending.slice(i * 3, i * 3 + 3)) {
      request.resolve(Response.json({ content: value, path: value, gateway: { name: value }, logLevel: value }));
    }
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  }, [index, name]);

  await open.click();
  await open.click();
  await batch(0);
  await change.click();
  await open.click();
  await batch(1);
  await answer(0, "stale");
  assert.equal(await archive.getAttribute("aria-busy"), "true", "an old completion must not clear the new loading state");
  assert.equal(await archive.textContent(), "");
  assert.doesNotMatch(await page.getByLabel("notes").textContent(), /stale/);
  await change.click();
  await open.click();
  await batch(2);
  await answer(2, "current");
  await archive.getByText("current").waitFor();
  await answer(1, "late");
  assert.equal(await archive.getAttribute("aria-busy"), "false");
  for (const label of ["archive", "diagnostics", "notes"]) assert.equal(await page.getByLabel(label).textContent(), "current");
  assert.equal(await page.getByRole("alert").textContent(), "");
  console.log("PASS settings requests deduplicated per project, stale results and loading flags isolated");
} finally {
  await browser.close();
}
