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
      import { useRef, useState } from "react";
      import { createRoot } from "react-dom/client";
      import { WorkspaceHeader } from "./src/components/workspace/workspace-header";
      import { RecoveryAttentionBanner } from "./src/components/checkpoints/recovery-attention-banner";
      import { useConversationScroll } from "./src/hooks/use-conversation-scroll";
      import { initializeI18n } from "./src/i18n";
      const noop = () => {};
      function Fixture() {
        const [status, setStatus] = useState("ready");
        const [reminders, setReminders] = useState("");
        const [observation, setObservation] = useState("");
        const [developerOptionsEnabled, setDeveloperOptionsEnabled] = useState(false);
        const endRef = useRef(null);
        const scroll = useConversationScroll({ chatKey: "thread", endRef });
        window.setStatus = setStatus;
        window.setReminders = setReminders;
        window.setObservation = setObservation;
        window.setDeveloperOptionsEnabled = setDeveloperOptionsEnabled;
        const recoveries = reminders ? [{
          id: "scene-save", status: "partial", needsUserAttention: true, sceneSaved: observation !== "clean",
          sceneVerified: !observation || observation === "clean",
          sceneSaveEvidence: observation ? undefined : { path: "Assets/Scenes/Example.unity", guid: "scene-guid" },
          autoReconcileStatus: observation,
          unverifiedTargets: ["Assets/" + "long-folder/".repeat(10) + "Part.asset"],
        }] : [];
        return <section className="relative flex h-screen flex-col overflow-hidden">
          <WorkspaceHeader activeProjectLabel="Fixture" activeChatTitle="Chat" activeView="chat"
            theme="light" showDoctorStartupPrompt={false} hasStartupIssue={false}
            healthErrors={0} healthWarnings={0} startupIssue="" loadingDoctor={false}
            loading={false} runtimeStarting={status === "connecting"} onToggleTheme={noop}
            error={status === "error" ? "Network error" : ""}
            chatStorageError={reminders ? "Chat save failed" : ""} chatStorageOwnerTitle={reminders}
            onRetryChatStorage={() => { window.retriedChat = true; }}
            persistentNotice={<RecoveryAttentionBanner recoveries={recoveries} busyId=""
              developerOptionsEnabled={developerOptionsEnabled}
              onOpenCheckpoints={noop} onPreviewRecovery={noop} onResolveRecovery={noop}
              onRecheckRecovery={() => { window.recheckedUnity = true; }} />}
            onDismissError={() => setStatus("ready")} onOpenDoctor={noop}
            onRetryStartupOrHealth={noop} onDismissDoctorPrompt={noop} />
          <article className="min-h-0 flex-1 overflow-auto" data-chat-body data-chat-history-scroll
            onScroll={event => scroll.onScroll(event.currentTarget)}>
            {Array.from({length: 30}, (_, i) => <div key={i} className="h-20" data-conversation-item-id={i}>Message {i}</div>)}
            <div ref={endRef} />
          </article>
        </section>;
      }
      initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Fixture />));
    ` },
    bundle: true, jsx: "automatic", write: false,
  }),
]);
const browser = await chromium.launch({ channel: process.platform === "win32" ? "msedge" : undefined });
try {
  const page = await browser.newPage({ locale: "en-US", viewport: { width: 620, height: 720 } });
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

  const reading = () => chat.evaluate(node => {
    const top = node.getBoundingClientRect().top;
    const row = [...node.querySelectorAll("[data-conversation-item-id]")].find(el => el.getBoundingClientRect().bottom > top);
    return [node.scrollTop, row?.dataset.conversationItemId, row?.getBoundingClientRect().top - top];
  });
  await chat.hover();
  await page.mouse.wheel(0, -930);
  await page.waitForFunction(() => {
    const node = document.querySelector("[data-chat-history-scroll]");
    return node.scrollTop > 0 && node.scrollHeight - node.scrollTop - node.clientHeight > 24;
  });
  const readingBefore = await reading();
  const storage = page.locator("[data-workspace-chat-storage-error]");
  const recovery = page.locator("[data-vrcforge-recovery-attention-banner]");
  const details = recovery.getByText("Write details", { exact: true });
  await page.evaluate(() => window.setReminders("Fixture chat"));
  await storage.waitFor();
  assert.equal(await recovery.count(), 0);
  await page.evaluate(() => window.setDeveloperOptionsEnabled(true));
  await recovery.getByText("Scene saved and verified", { exact: true }).waitFor();
  assert.equal(await recovery.getByRole("alert").count(), 0);
  const shortStorage = await storage.boundingBox();
  await page.evaluate(() => {
    window.setReminders("Long conversation title ".repeat(14));
    window.setStatus("connecting");
  });
  const transient = page.locator("[data-workspace-notices]").getByRole("status");
  await transient.waitFor();
  const storageBounds = await storage.boundingBox();
  const recoveryBounds = await recovery.boundingBox();
  const transientBounds = await transient.boundingBox();
  assert.ok(storageBounds.height > shortStorage.height, "the title actually wrapped at this viewport");
  assert.ok(storageBounds.y + storageBounds.height <= recoveryBounds.y);
  assert.ok(recoveryBounds.y + recoveryBounds.height <= transientBounds.y);
  assert.match(await recovery.innerText(), /Unity operations to review/);
  assert.equal(await recovery.getByText("Assets/Scenes/Example.unity", { exact: true }).isVisible(), false);
  await storage.getByRole("button", { name: "Retry", exact: true }).click();
  await recovery.getByRole("button", { name: "Recheck", exact: true }).click();
  assert.deepEqual(await page.evaluate(() => [window.retriedChat, window.recheckedUnity]), [true, true]);
  await details.click();
  await recovery.getByText("Assets/Scenes/Example.unity", { exact: true }).waitFor();
  assert.deepEqual(await reading(), readingBefore);
  await page.evaluate(() => window.setObservation("clean"));
  await recovery.getByText("Scene state verified", { exact: true }).waitFor();
  assert.equal(await recovery.getByText("Scene saved and verified", { exact: true }).count(), 0);
  await page.evaluate(() => window.setObservation("unverified"));
  await recovery.getByText("Scene saved", { exact: true }).waitFor();
  assert.equal(await recovery.getByRole("alert").count(), 0);
  await page.evaluate(() => window.setObservation("failed"));
  await recovery.getByRole("alert").waitFor();
  await recovery.getByText("The recheck found a problem with the saved scene.", { exact: true }).waitFor();
  await page.evaluate(() => {
    window.setReminders("");
    window.setStatus("ready");
  });
  await recovery.waitFor({ state: "detached" });
  assert.deepEqual(await chat.boundingBox(), originalBounds);
  assert.deepEqual(await reading(), readingBefore);
  console.log("PASS real chat and Unity reminders stack, remain clickable, and preserve the visible history row on wrapping and removal");
} finally {
  await browser.close();
}
