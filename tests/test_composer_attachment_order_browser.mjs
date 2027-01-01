import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { build } from "esbuild";
import postcss from "postcss";
import tailwind from "tailwindcss";

const tauriMock = `
let onDrop;
export const getCurrentWebview = () => ({ onDragDropEvent: callback => {
  onDrop = callback;
  window.dispatchNativeDrop = payload => onDrop({ payload });
  return Promise.resolve(() => {});
} });
`;
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { useState } from "react";
    import { mockConvertFileSrc } from "@tauri-apps/api/mocks";
    if (window.__TAURI_INTERNALS__) mockConvertFileSrc("windows");
    import { flushSync } from "react-dom";
    import { createRoot } from "react-dom/client";
    import { initializeI18n } from "./src/i18n";
    import { Composer } from "./src/components/chat/composer";
    import { useComposerDraft } from "./src/hooks/use-composer-draft";
    import { useComposerAttachments } from "./src/hooks/use-composer-attachments";

    const image = { id: "image", name: "screenshot.png", type: "image/png", size: 68, payloadKind: "data_url",
      dataUrl: "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j9t0AAAAASUVORK5CYII=" };
    const file = { id: "file", name: "notes.zip", type: "application/zip", size: 10, payloadKind: "vault_file" };
    const quote = id => ({ id: "selection-" + id, name: "Selected text", type: "text/plain", size: 1, payloadKind: "text", text: id });
    function Fixture() {
      const draft = useComposerDraft("order-fixture", "", true);
      const [destination, setDestination] = useState("A");
      const [questionPromptVisible, setQuestion] = useState(false);
      window.attached ||= [];
      window.switchDestination = () => flushSync(() => setDestination("B"));
      window.populateInOrder = question => flushSync(() => {
        setQuestion(question);
        draft.setAttachments([image, quote("first"), file, quote("last")]);
      });
      window.populateOutOfOrder = () => flushSync(() => {
        draft.setAttachments([]);
        const appendImage = draft.reserveAttachmentAppend();
        draft.reserveAttachmentAppend()(() => [quote("first")]);
        const appendFile = draft.reserveAttachmentAppend();
        draft.reserveAttachmentAppend()(() => [quote("last")]);
        appendFile(() => [file]);
        appendImage(() => [image]);
      });
      const composerAttachments = useComposerAttachments({ scope: draft.scope, setAttachments: draft.setAttachments,
        reserveAttachmentAppend: draft.reserveAttachmentAppend, endpoint: "http://127.0.0.1:43123", developerOptionsEnabled: false,
        activeChatId: "fixture", ensureActiveChat: () => "fixture", readComposerAttachments: () => draft.read().attachments,
        cancelPrediction: () => {}, showTransientFailure: () => {}, actionErrorMessage: (_key, cause) => String(cause) });
      window.prepareQuoteRemoval = () => flushSync(() => {
        draft.setInput("Keep only my written request");
        draft.setAttachments([]);
        composerAttachments.addQuote("Quoted sentence");
      });
      return <Composer input={draft.input} setInput={draft.setInput} attachments={draft.attachments}
        questionPromptVisible={questionPromptVisible} providerLabel="ChatGPT" model="Fixture model"
        sending={false} onSubmit={() => {}} onSwitchMode={() => {}}
        onAttachFiles={files => {
          window.attached.push({ destination, names: Array.from(files || []).map(file => file.name) });
          window.nativeDropDone = true;
        }}
        onRemoveAttachment={id => draft.setAttachments(current => current.filter(attachment => attachment.id !== id))} />;
    }
    void initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Fixture />));
  ` },
  plugins: [{ name: "mock-tauri-drop", setup(build) {
    build.onResolve({ filter: /^@tauri-apps\/api\/webview$/ }, args => ({ path: args.path, namespace: "tauri-mock" }));
    build.onLoad({ filter: /.*/, namespace: "tauri-mock" }, () => ({ contents: tauriMock, loader: "js" }));
  } }],
  bundle: true, write: false, format: "iife", jsx: "automatic",
});
const css = await postcss([tailwind("tailwind.config.ts")]).process("@tailwind base; @tailwind utilities;", { from: undefined });
const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage({ locale: "en-US" });
  let releaseFileFetch;
  let fileFetchStarted;
  let startFileFetch;
  fileFetchStarted = new Promise(resolve => { startFileFetch = resolve; });
  const reads = [];
  await page.route("**/*", async route => {
    reads.push(route.request().url());
    if (reads.length === 1) {
      startFileFetch();
      await new Promise(resolve => { releaseFileFetch = resolve; });
    }
    await route.fulfill({ status: 200, contentType: "text/plain", body: "fixture-content" });
  });
  await page.setContent('<main id="root"></main>');
  await page.evaluate(() => { window.__TAURI_INTERNALS__ = {}; window.attached = []; });
  await page.addStyleTag({ content: css.css });
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  await page.waitForFunction(() => typeof window.populateInOrder === "function");
  await page.waitForFunction(() => typeof window.dispatchNativeDrop === "function");
  const dropForm = page.locator("form");
  await dropForm.evaluate(form => {
    const transfer = new DataTransfer();
    transfer.items.add(new File(["fixture-content"], "note.txt", { type: "text/plain" }));
    form.dispatchEvent(new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: transfer }));
  });
  const bounds = await dropForm.boundingBox();
  await page.evaluate(({ x, y }) => window.dispatchNativeDrop({
    type: "drop", position: { x: x - 1, y }, paths: ["C:/outside/note.txt"],
  }), bounds);
  assert.deepEqual(reads, [], "drops outside the composer must not read a file");
  await page.evaluate(({ x, y }) => { window.nativeDropDone = false; void window.dispatchNativeDrop({ type: "drop", position: { x, y }, paths: ["C:/selected folder/note.txt"] }); },
    { x: bounds.x + bounds.width / 2, y: bounds.y + bounds.height / 2 });
  await fileFetchStarted;
  assert.deepEqual(reads, ["http://asset.localhost/" + encodeURIComponent("C:/selected folder/note.txt")]);
  await page.evaluate(() => window.switchDestination());
  releaseFileFetch();
  await page.waitForFunction(() => window.nativeDropDone);
  assert.deepEqual(await page.evaluate(() => window.attached), [{ destination: "A", names: ["note.txt"] }],
    "the DOM notification is ignored and a slow native read stays with the chat active when it started");
  await page.evaluate(({ x, y }) => window.dispatchNativeDrop({ type: "drop", position: { x, y }, paths: ["C:/note.txt"] }),
    { x: bounds.x + bounds.width / 2, y: bounds.y + bounds.height / 2 });
  assert.deepEqual(await page.evaluate(() => window.attached), [
    { destination: "A", names: ["note.txt"] }, { destination: "B", names: ["note.txt"] },
  ], "a second deliberate drag is accepted by the newly active chat");
  const webPage = await browser.newPage({ locale: "en-US" });
  await webPage.setContent('<main id="root"></main>');
  await webPage.addStyleTag({ content: css.css });
  await webPage.addScriptTag({ content: bundle.outputFiles[0].text });
  await webPage.waitForFunction(() => typeof window.populateInOrder === "function");
  await webPage.locator("form").evaluate(form => {
    const transfer = new DataTransfer();
    transfer.items.add(new File(["web-content"], "web-note.txt", { type: "text/plain" }));
    form.dispatchEvent(new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: transfer }));
  });
  assert.deepEqual(await webPage.evaluate(() => window.attached), [{ destination: "A", names: ["web-note.txt"] }],
    "the browser continues to use its DOM drop event");
  await webPage.close();
  const attachmentOrder = () => page.locator("form").evaluate(form => {
    const previews = Array.from(form.querySelectorAll('img[alt="screenshot.png"], [data-composer-selected-text-chip], [data-app-tooltip^="notes.zip ·"]'));
    const input = form.querySelector("textarea").getBoundingClientRect();
    const plus = form.querySelector("[data-composer-action-menu]").getBoundingClientRect();
    return {
      order: previews.map(node => node.matches("img") ? "image" : node.matches("[data-composer-selected-text-chip]") ? "quote" : "file"),
      aboveInput: previews.every(node => node.getBoundingClientRect().bottom <= input.top),
      controlsAlongsideInput: plus.top < input.bottom && plus.bottom > input.top,
    };
  });
  for (const [width, question] of [[900, false], [375, false], [900, true], [375, true]]) {
    await page.setViewportSize({ width, height: 600 });
    await page.evaluate(question => window.populateInOrder(question), question);
    const layout = await attachmentOrder();
    assert.deepEqual(layout.order, ["image", "quote", "file", "quote"]);
    assert.equal(layout.aboveInput, true, `all previews are above the input at ${width}px, question=${question}`);
    if (question) assert.equal(layout.controlsAlongsideInput, true);
  }
  await page.evaluate(() => window.populateOutOfOrder());
  assert.deepEqual((await attachmentOrder()).order, ["image", "quote", "file", "quote"], "slow reads retain the order in which items were added");
  await page.locator("[data-composer-selected-text-remove]").first().click();
  assert.deepEqual((await attachmentOrder()).order, ["image", "file", "quote"], "removing an earlier quote preserves later items");
  await page.evaluate(() => window.prepareQuoteRemoval());
  assert.equal(await page.locator("[data-composer-selected-text-chip]").count(), 1, "the selected passage enters the attachment list as a separate quote");
  await page.locator("[data-composer-selected-text-remove]").first().click();
  assert.equal(await page.locator("textarea").inputValue(), "Keep only my written request",
    "removing a selected-text attachment leaves the handwritten request unchanged");
  console.log("PASS composer attachment order, position, late reads and quote removal");
} finally {
  await browser.close();
}
