import assert from "node:assert/strict";
import { build } from "esbuild";
import { chromium } from "playwright";

const coreErrors = {
  unityPluginInstalled: { status: "error", message: "VRCForge Unity plugin is not installed completely." },
  mcpPackageConfigured: { status: "error", message: "VRCForge MCP Core is not installed in the selected project." },
};
const full = {
  ok: false,
  version: "1.12.0-next",
  portableMode: true,
  state: { selectedProjectPath: "D:/fixture/Avatar" },
  components: {
    ...coreErrors,
    externalAgentConnection: { status: "ok", message: "An authenticated external Agent is connected." },
  },
};
const lightweight = {
  ...full,
  deferredDiagnostics: true,
  components: {
    unityPluginInstalled: { status: "unknown", message: "Unity plugin status is refreshing." },
    mcpPackageConfigured: { status: "unknown", message: "VRCForge MCP Core status is refreshing." },
  },
};

const bundle = await build({
  stdin: {
    resolveDir: process.cwd(), loader: "tsx", contents: `
      import { useState } from "react";
      import { createRoot } from "react-dom/client";
      import { WorkspaceHeader } from "./src/components/workspace/workspace-header";
      import { useDoctorStartupPrompt } from "./src/features/doctor/use-doctor-startup-prompt";
      import { initializeI18n } from "./src/i18n";
      const noop = () => {};
      function Fixture() {
        const [snapshot, setSnapshot] = useState({ health: ${JSON.stringify(full)}, tick: 0 });
        window.applyHealth = health => setSnapshot(current => ({ health, tick: current.tick + 1 }));
        const [workspace, setWorkspace] = useState(null);
        window.applyWorkspace = setWorkspace;
        const { healthErrors, healthWarnings, showDoctorPrompt, dismissDoctorPrompt } =
          useDoctorStartupPrompt("http://127.0.0.1", true, snapshot.health, workspace?.path, workspace?.components);
        return <main data-tick={snapshot.tick}>
          <WorkspaceHeader activeProjectLabel="Fixture" activeChatTitle="Chat" activeView="chat"
            theme="light" showDoctorStartupPrompt={showDoctorPrompt} hasStartupIssue={false}
            healthErrors={healthErrors} healthWarnings={healthWarnings} startupIssue="" loadingDoctor={false}
            loading={false} error="" onToggleTheme={noop} onOpenDoctor={noop}
            onRetryStartupOrHealth={noop} onDismissDoctorPrompt={dismissDoctorPrompt} />
        </main>;
      }
      initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Fixture />));
    `,
  },
  bundle: true, jsx: "automatic", write: false,
});

const browser = await chromium.launch({ channel: process.platform === "win32" ? "msedge" : undefined });
try {
  const page = await browser.newPage({ locale: "en-US" });
  await page.setContent("<div id='root'></div>");
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  const banner = page.getByRole("status").filter({ hasText: "Some checks need attention" });
  let tick = 0;
  const applyHealth = async (health) => {
    await page.evaluate((snapshot) => window.applyHealth(snapshot), health);
    await page.locator(`main[data-tick='${++tick}']`).waitFor();
  };

  await banner.waitFor();
  assert.match(await banner.textContent(), /2 errors/);
  await applyHealth(lightweight);
  assert.match(await banner.textContent({ timeout: 500 }), /2 errors/, "Pending health must keep the verified findings visible.");
  await banner.getByRole("button", { name: "Dismiss" }).click();
  await banner.waitFor({ state: "detached" });

  await applyHealth({ ...full, components: {
    ...coreErrors,
    externalAgentConnection: { status: "unknown", message: "External Agent access is ready; waiting for a connection." },
  } });
  assert.equal(await banner.count(), 0, "Agent presence changes must not undo Ignore.");

  await applyHealth({ ...full, components: { mcpPackageConfigured: coreErrors.mcpPackageConfigured } });
  assert.equal(await banner.count(), 0, "Resolving one ignored error must not re-show another.");
  await applyHealth(full);
  await banner.waitFor();
  assert.match(await banner.textContent(), /2 errors/, "A confirmed recurring error must remain actionable.");

  await banner.getByRole("button", { name: "Dismiss" }).click();
  const otherProject = { selectedProjectPath: "D:/fixture/Other" };
  await applyHealth({ ...lightweight, state: otherProject });
  assert.equal(await banner.count(), 0, "The previous project's verified findings must not cross projects.");
  await applyHealth({ ...full, state: otherProject });
  await banner.waitFor();
  await page.evaluate(() => window.applyWorkspace({ path: "D:/fixture/Avatar" }));
  await banner.waitFor({ state: "detached" });
  await page.evaluate(() => window.applyWorkspace({
    path: "D:/fixture/Avatar",
    components: { mcpPackageConfigured: { status: "error", message: "Core absent in this workspace." } },
  }));
  await banner.waitFor();
  assert.match(await banner.textContent(), /1 error/);
  await page.evaluate(() => window.applyWorkspace({ path: "" }));
  await banner.waitFor({ state: "detached" });
  console.log("PASS Doctor prompt survives lightweight refresh and Ignore follows unresolved findings in the same project");
} finally {
  await browser.close();
}
