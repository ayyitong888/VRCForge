import assert from "node:assert/strict";
import { createServer } from "node:http";
import { build } from "esbuild";
import { chromium } from "playwright";
import { selectAppOption } from "./fixtures/app-select.mjs";

const fixture = [
  'import React, { useState } from "react";',
  'import { createRoot } from "react-dom/client";',
  'import { initializeI18n } from "./src/i18n";',
  'import { ExternalAgentConnectorsPanel } from "./src/components/settings/external-agent-connectors-panel";',
  'import { useSettingsWorkspaceController } from "./src/hooks/use-settings-workspace-controller";',
  'window.copies = [];',
  'window.gatewayChanges = [];',
  'function Fixture() {',
  '  const [status, setStatus] = useState(null);',
  '  const settings = useSettingsWorkspaceController({ endpoint: location.origin, runtimeConnected: true,',
  '    activeProjectPath: "project-a", setActiveView() {}, startRuntime() {}, refresh() {}, setError() {}, setDoctorMessage() {} });',
  '  window.setConnectorStatus = setStatus;',
  '  return <ExternalAgentConnectorsPanel status={settings.connectorStatus || status} loading={settings.loadingConnectors} runtimeConnected={true}',
  '    message="" selectedProjectPath="project-a" onCopy={(text) => window.copies.push(text)}',
  '    onRefresh={() => void settings.loadConnectors()}',
  '    onInstall={(client) => void settings.runConnectorAction(client, "install")}',
  '    onUninstall={(client) => void settings.runConnectorAction(client, "uninstall")}',
  '    onToggleGateway={(enabled) => window.gatewayChanges.push(enabled)} />;',
  '}',
  'initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Fixture />));',
].join("\n");
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: fixture },
  bundle: true, write: false, format: "iife", jsx: "automatic",
});
const server = createServer((request, response) => {
  if (request.url === "/fixture.js") {
    response.setHeader("Content-Type", "text/javascript");
    return response.end(bundle.outputFiles[0].text);
  }
  response.setHeader("Content-Type", "text/html");
  response.end('<div id="root"></div><script src="/fixture.js"></script>');
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
let browser;
try {
  browser = await chromium.launch({ headless: true, channel: "msedge" });
  const page = await browser.newPage();
  await page.addInitScript(() => {
    if (!sessionStorage.getItem("connector-fixture-seeded")) {
      localStorage.setItem("vrcforge.genericMcpConfigPath", "C:/fixtures/A.json");
      sessionStorage.setItem("connector-fixture-seeded", "yes");
    }
  });
  await page.goto("http://127.0.0.1:" + server.address().port);
  await page.waitForFunction(() => Boolean(window.setConnectorStatus));
  const now = Date.now() / 1000;
  const config = '{"mcpServers":{"fixture":{}}}';
  const setup = {
    ok: true, contextProjectPath: "project-a",
    gateway: { enabled: false },
    clients: { deepseekHarness: { installed: true } },
    clientConfigs: { generic: { text: config } },
    connectorActions: { deepseekHarness: {
      action: "install", ok: true, verificationScope: "installation_self_test",
      verificationExpiresAt: now + 60, handshake: { ready: true },
    } },
  };
  const show = async (next, nextVerification) => {
    await page.evaluate((value) => window.setConnectorStatus(value), next);
    await page.locator(`[data-connector-verification="${nextVerification}"]`).waitFor();
  };
  const summary = page.locator("[data-connector-gateway]");
  const verification = page.locator("[data-connector-verification]");
  await show(setup, "disabled");
  assert.equal(await summary.getAttribute("data-connector-gateway", { timeout: 1500 }), "disabled");
  assert.equal(await summary.getAttribute("data-connector-config"), "installed");
  assert.equal(await verification.getAttribute("data-connector-verification"), "disabled");
  assert.equal(await page.locator("button[aria-pressed]").count(), 1);
  const gatewayToggle = page.getByRole("button", { name: /Connect external Agents/ });
  assert.equal(await gatewayToggle.getAttribute("aria-pressed"), "false");
  assert.equal(await page.getByText(/You enable external access here\. External agents follow the app’s current Permission Mode \(Restricted, Auto Approve, or Full Permission\)/).count(), 1);
  await gatewayToggle.click();
  assert.deepEqual(await page.evaluate(() => window.gatewayChanges), [true]);
  const details = page.locator("[data-connector-agent-instructions] details");
  assert.equal(await details.getAttribute("open"), null);
  await page.getByRole("button", { name: "Copy general connection instructions" }).click();
  assert.ok((await page.evaluate(() => window.copies[0])).endsWith(config));
  await details.locator("summary").click();
  assert.equal(await details.locator("pre").textContent(), config);

  await show({ ...setup, gateway: { ...setup.gateway, enabled: true, pendingApprovalCount: 2 } }, "bridge-checked");
  assert.equal(await summary.getAttribute("data-connector-gateway"), "enabled");
  assert.equal(await verification.getAttribute("data-connector-verification"), "bridge-checked");
  assert.match(await summary.innerText(), /2 operations awaiting approval/);
  assert.equal(await gatewayToggle.getAttribute("aria-pressed"), "true");
  await gatewayToggle.click();
  assert.deepEqual(await page.evaluate(() => window.gatewayChanges), [true, false]);
  await show({ ...setup, gateway: { enabled: true }, connectorActions: {} }, "unchecked");
  assert.equal(await verification.getAttribute("data-connector-verification"), "unchecked");
  await show({ ...setup, gateway: { enabled: true }, connectorActions: { deepseekHarness: {
    ...setup.connectorActions.deepseekHarness, verificationExpiresAt: now - 1,
  } } }, "expired");
  assert.equal(await verification.getAttribute("data-connector-verification"), "expired");

  // Keep the real settings controller in the loop. Requests terminate at the
  // fixture and never touch a real MCP config file.
  const requests = [];
  const connectorsEndpoint = "/api/app/external-agent/connectors";
  const genericSetup = { ...setup, clients: { ...setup.clients, generic: { installed: true, configPath: "C:/fixtures/A.json" } } };
  await page.route(`**${connectorsEndpoint}**`, (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = request.method() === "GET" ? url.searchParams.get("configPath") : request.postDataJSON().configPath;
    requests.push([url.pathname, path]);
    return route.fulfill({ json: {
      ...genericSetup, clients: { ...genericSetup.clients, generic: { installed: !url.pathname.endsWith("/uninstall"), configPath: path } },
    } });
  });
  await page.evaluate((state) => window.setConnectorStatus(state), genericSetup);
  await selectAppOption(page.getByRole("combobox", { name: "Target Agent" }), "generic");
  await page.getByText("Advanced config and diagnostics", { exact: true }).click();
  const wizardPath = page.locator("#connector-agent-config-path");
  const diagnosticsPath = page.locator("#generic-mcp-config-path");
  assert.equal(await diagnosticsPath.inputValue(), "C:/fixtures/A.json");
  await wizardPath.fill("C:/fixtures/B.json");
  assert.equal(await diagnosticsPath.inputValue(), "C:/fixtures/B.json");
  const expectConnectorRequest = async (button, path, configPath) => {
    await Promise.all([page.waitForResponse(res => new URL(res.url()).pathname === path), button.click()]);
    assert.deepEqual(requests.at(-1), [path, configPath]);
  };
  await expectConnectorRequest(page.getByRole("button", { name: "Refresh", exact: true }), connectorsEndpoint, "C:/fixtures/B.json");
  const genericDiagnostics = page.locator("div[data-onboarding-client=generic]").filter({ has: diagnosticsPath });
  await expectConnectorRequest(genericDiagnostics.getByRole("button", { name: "Remove MCP config", exact: true }), connectorsEndpoint + "/uninstall", "C:/fixtures/B.json");
  await diagnosticsPath.fill("C:/fixtures/C.json");
  assert.equal(await wizardPath.inputValue(), "C:/fixtures/C.json");
  await expectConnectorRequest(page.getByRole("button", { name: "Install MCP config", exact: true }), connectorsEndpoint + "/install", "C:/fixtures/C.json");
  await expectConnectorRequest(genericDiagnostics.getByRole("button", { name: "Install STDIO config", exact: true }), connectorsEndpoint + "/install", "C:/fixtures/C.json");
  await page.reload();
  await page.getByText("Advanced config and diagnostics", { exact: true }).click();
  assert.equal(await diagnosticsPath.inputValue(), "C:/fixtures/C.json");
  console.log("PASS: gateway status, verification, and one persisted MCP path for diagnostics, refresh, installation and removal.");
} finally {
  await browser?.close();
  server.closeAllConnections();
  await new Promise((resolve) => server.close(resolve));
}
