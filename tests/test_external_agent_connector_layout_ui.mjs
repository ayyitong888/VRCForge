import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { build } from "esbuild";
import { chromium } from "playwright";
import postcss from "postcss";
import tailwind from "tailwindcss";

const { connector: copy } = JSON.parse(await readFile("src/locales/en-US.json", "utf8"));
const { css } = await postcss([tailwind]).process(
  (await readFile("src/theme.css", "utf8")) + "\n@tailwind base; @tailwind utilities;",
  { from: "src/styles.css" },
);
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { initializeI18n } from "./src/i18n";
    import { ExternalAgentConnectorsPanel } from "./src/components/settings/external-agent-connectors-panel";
    window.actions = [];
    function Fixture() {
      const [conflict, setConflict] = useState(true);
      window.setConflict = setConflict;
      const status = {
        gateway: { enabled: true },
        clients: { deepseekHarness: { installed: true, bindingConflict: conflict,
          bindingMatchesCurrent: !conflict, bindingTarget: "other-profile" } },
        clientConfigs: { generic: { text: "stdio-config" }, genericHttp: { text: "http-config" } },
      };
      return <ExternalAgentConnectorsPanel status={status} loading={false} runtimeConnected
        message="" selectedProjectPath="project-a" onCopy={text => window.actions.push(["copy", text])}
        onInstall={id => window.actions.push(["install", id])}
        onUninstall={id => window.actions.push(["remove", id])} />;
    }
    initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Fixture />));
  ` },
  bundle: true, write: false, jsx: "automatic",
});
const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage({ viewport: { width: 1050, height: 850 } });
  page.setDefaultTimeout(4000);
  await page.route("**/*", route => route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' }));
  await page.goto("https://fixture.test/");
  await page.addStyleTag({ content: css });
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  await page.getByText(copy.diagnostics, { exact: true }).click();
  const row = page.locator("details [data-onboarding-client=deepseekHarness]");
  const wizardInstall = page.getByRole("button", { name: copy.install, exact: true });
  const install = row.getByRole("button", { name: "Install", exact: true });
  const remove = row.getByRole("button", { name: copy.remove, exact: true });
  const warning = row.getByText(copy.bindingConflictHint.replace("{{target}}", "other-profile"));
  await warning.waitFor();
  for (const button of [wizardInstall, install, remove]) {
    assert.equal(await button.isDisabled(), true, await button.innerText());
    await button.evaluate(element => element.click());
  }
  assert.deepEqual(await page.evaluate(() => window.actions), []);
  await page.evaluate(() => window.setConflict(false));
  await warning.waitFor({ state: "detached" });
  await wizardInstall.click();
  await install.click();
  await remove.click();
  assert.deepEqual(await page.evaluate(() => window.actions.splice(0)), [
    ["install", "deepseekHarness"], ["install", "deepseekHarness"], ["remove", "deepseekHarness"],
  ]);

  const generic = page.locator("details [data-onboarding-client=generic]");
  for (const label of [copy.genericGuideTitle, copy.genericStdioHint, copy.genericHttpHint, copy.genericAutoTitle]) {
    assert.ok(await generic.getByText(label, { exact: true }).isVisible(), label);
  }
  assert.deepEqual(await generic.getByRole("listitem").allTextContents(), [
    copy.genericStepConfig, copy.genericStepTransport, copy.genericStepReload,
  ]);
  const stdio = generic.getByRole("button", { name: copy.copyStdio });
  const http = generic.getByRole("button", { name: copy.copyHttp });
  const input = generic.getByRole("textbox", { name: copy.genericPathLabel });
  const auto = generic.getByRole("button", { name: copy.genericInstallStdio });
  assert.ok(await auto.isDisabled());
  await stdio.click();
  await http.click();
  assert.deepEqual(await page.evaluate(() => window.actions), [["copy", "stdio-config"], ["copy", "http-config"]]);
  await input.fill("client.json");
  await auto.click();
  assert.deepEqual(await page.evaluate(() => window.actions.at(-1)), ["install", "generic"]);
  for (const width of [1050, 390]) {
    await page.setViewportSize({ width, height: 850 });
    const [left, right, field, label, title] = await Promise.all([
      stdio, http, input, generic.getByText(copy.genericPathLabel, { exact: true }), generic.getByText(copy.genericAutoTitle),
    ].map(locator => locator.boundingBox()));
    if (width > 640) assert.ok(left.x + left.width < right.x && Math.abs(left.y - right.y) < 2);
    else assert.ok(left.y + left.height < right.y);
    assert.ok(right.y + right.height < title.y && title.y < field.y);
    assert.equal(field.height, 36);
    assert.ok(Math.abs(field.width - label.width) < 2 && field.width > width * 0.65);
  }
} finally {
  await browser.close();
}
