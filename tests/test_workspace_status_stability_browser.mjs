import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { build } from "esbuild";
import { chromium } from "playwright";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const [theme, utilities, bundle] = await Promise.all([
  readFile("src/theme.css", "utf8"),
  postcss([tailwindcss]).process("@tailwind base;\n@tailwind utilities;", { from: "src/styles.css" }),
  build({
    stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
      import { useState } from "react";
      import { createRoot } from "react-dom/client";
      import { WorkspaceHeader } from "./src/components/workspace/workspace-header";
      import { initializeI18n } from "./src/i18n";
      const noop = () => {};
      function Fixture() {
        const [status, setStatus] = useState("ready");
        window.setStatus = setStatus;
        return <section className="relative flex h-screen flex-col overflow-hidden">
          <WorkspaceHeader activeProjectLabel="Fixture" activeChatTitle="Chat" activeView="chat"
            theme="light" showDoctorStartupPrompt={false} hasStartupIssue={false}
            healthErrors={0} healthWarnings={0} startupIssue="" loadingDoctor={false}
            loading={false} runtimeStarting={status === "connecting"} onToggleTheme={noop}
            error={status === "error" ? "Network error" : ""}
            onDismissError={() => setStatus("ready")} onOpenDoctor={noop}
            onRetryStartupOrHealth={noop} onDismissDoctorPrompt={noop} />
          <article className="flex-1" data-chat-body>Chat body</article>
        </section>;
      }
      initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Fixture />));
    ` },
    bundle: true, jsx: "automatic", write: false,
  }),
]);
const browser = await chromium.launch({ channel: process.platform === "win32" ? "msedge" : undefined });
try {
  const page = await browser.newPage();
  await page.setContent("<div id='root'></div>");
  await page.addStyleTag({ content: `${theme}\n${utilities.css}` });
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  const chat = page.locator("[data-chat-body]");
  await chat.waitFor();
  const originalBounds = await chat.boundingBox();
  await page.evaluate(() => window.setStatus("connecting"));
  await page.locator("[data-workspace-notices]").getByRole("status").waitFor();
  assert.deepEqual(await chat.boundingBox(), originalBounds);
  await page.evaluate(() => window.setStatus("error"));
  const error = page.locator("[data-workspace-notices]").getByRole("alert");
  await error.waitFor();
  assert.deepEqual(await chat.boundingBox(), originalBounds);
  await error.getByRole("button").click();
  await error.waitFor({ state: "detached" });
  assert.deepEqual(await chat.boundingBox(), originalBounds);
  console.log("PASS connecting and error notices preserve conversation geometry and stay actionable");
} finally {
  await browser.close();
}
