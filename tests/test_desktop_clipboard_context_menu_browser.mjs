import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createServer } from "node:http";
import { build } from "esbuild";
import { chromium } from "playwright";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const fixture = `
  import React, { useState } from "react";
  import { createRoot } from "react-dom/client";
  import i18n from "i18next";
  import { initReactI18next } from "react-i18next";
  import en from "./src/locales/en-US.json";
  import { TextEditContextMenu } from "./src/components/common/text-edit-context-menu";
  import { Composer } from "./src/components/chat/composer";
  import { SupportFeedbackPanel } from "./src/components/settings/support-feedback-panel";
  import { OutputBlock } from "./src/components/ui/output-block";
  import { selectedTextAttachment } from "./src/lib/conversation-utils";
  await i18n.use(initReactI18next).init({ lng: "en-US", resources: { "en-US": { translation: en } } });
  const probe = window.probe = { webReads: 0, webWrites: 0, native: [], attached: [] };
  const clipboard = navigator.clipboard;
  window.readClipboard = () => clipboard.readText();
  window.seedClipboard = async (type) => {
    if (type === "text") return clipboard.writeText("粘贴文字");
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 1;
    const png = await new Promise(resolve => canvas.toBlob(resolve));
    return clipboard.write([new ClipboardItem({ "image/png": png })]);
  };
  Object.defineProperty(navigator, "clipboard", { value: {
    readText: async () => { probe.webReads++; throw new DOMException("User denied clipboard read", "NotAllowedError"); },
    writeText: async (text) => {
      probe.webWrites++;
      if (text === "Redacted fixture preview") throw new DOMException("Clipboard unavailable", "NotAllowedError");
      await clipboard.writeText(text);
    },
  } });
  document.execCommand = () => false;
  window.isTauri = true;
  window.__TAURI_INTERNALS__ = {
    metadata: { currentWindow: { label: "main" }, currentWebview: { label: "main" } },
    transformCallback: () => 0,
    async invoke(command, args) {
      if (command.startsWith("plugin:event|")) return 1;
      if (command === "preview_support_feedback") return { ok: true, text: "Redacted fixture preview" };
      assertCommand(command);
      const field = document.activeElement;
      probe.native.push([args.action, field.tagName]);
      if (!window.replayFilePaste || args.action !== "paste") {
        await window.dispatchEditCommand(args.action);
        return;
      }
      const clipboardData = new DataTransfer();
      clipboardData.items.add(new File(["file"], "notes.txt", { type: "text/plain", lastModified: 1 }));
      const event = new ClipboardEvent("paste", { clipboardData, bubbles: true, cancelable: true });
      // Chromium can wrap the same clipboard entry as two File objects at different times.
      Object.defineProperty(clipboardData, "files", {
        value: [new File(["file"], "notes.txt", { type: "text/plain", lastModified: 2 })],
      });
      field.dispatchEvent(event);
    },
  };
  function assertCommand(command) {
    if (command !== "edit_focused_webview") throw new Error("Unexpected command: " + command);
  }
  function Fixture() {
    const [input, setInput] = useState("Original draft");
    const [quotes, setQuotes] = useState([]);
    return <><TextEditContextMenu onQuoteSelection={(text) => {
      setQuotes(current => [...current, selectedTextAttachment(text)]);
      window.getSelection()?.removeAllRanges();
      document.querySelector("[data-vrcforge-composer-dropzone] textarea")?.focus();
    }} /><Composer input={input} setInput={setInput} attachments={quotes}
      sending={false} onSubmit={() => {}} onSwitchMode={() => {}}
      onAttachFiles={files => probe.attached.push(...files.map(file => [file.name, file.type]))} />
      <input aria-label="Editable field" defaultValue="Sample value" />
      <div data-chat-quote-content>Chat selection</div>
      <div data-chat-quote-content><span data-chat-selection-excluded>Excluded text</span></div>
      <pre><code>Code selection</code></pre>
      <OutputBlock label="Diagnostic output" value="Output selection" />
      <button type="button">Ordinary button</button>
      <div data-empty-surface style={{ height: 20 }} />
      <SupportFeedbackPanel endpoint={location.origin} /></>;
  }
  createRoot(document.getElementById("root")).render(<Fixture />);
`;

const { outputFiles } = await build({
  stdin: { contents: fixture, resolveDir: process.cwd(), loader: "tsx" },
  bundle: true,
  format: "esm",
  write: false,
});
const theme = await readFile("src/theme.css", "utf8");
const { css } = await postcss([tailwindcss]).process(theme + "\n@tailwind base; @tailwind utilities;", { from: "src/styles.css" });
const server = createServer((request, response) => {
  if (request.url === "/fixture.js") {
    response.setHeader("Content-Type", "application/javascript");
    response.end(outputFiles[0].text);
  } else {
    response.setHeader("Content-Type", "text/html");
    response.end(`<style>${css}</style><div id="root"></div><script type="module" src="/fixture.js"></script>`);
  }
});
await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));

let browser;
try {
  // Chromium headless shell supplies a private in-memory clipboard.
  browser = await chromium.launch({ headless: true });
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  const cdp = await page.context().newCDPSession(page);
  await page.exposeFunction("dispatchEditCommand", (action) => {
    const [command, code, key] = { paste: ["Paste", "KeyV", "v"], copy: ["Copy", "KeyC", "c"], cut: ["Cut", "KeyX", "x"] }[action];
    return cdp.send("Input.dispatchKeyEvent", {
      type: "rawKeyDown", modifiers: 2, code, key,
      windowsVirtualKeyCode: key.toUpperCase().charCodeAt(0), commands: [command],
    });
  });
  const origin = `http://127.0.0.1:${server.address().port}`;
  await page.context().grantPermissions(["clipboard-read", "clipboard-write"], { origin });
  await page.goto(origin);
  const input = page.getByRole("textbox", { name: "Type anything" });
  await input.waitFor();
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  const choose = async (action) => {
    await input.click({ button: "right" });
    await page.getByRole("menu").getByText(action, { exact: true }).click({ timeout: 5000 });
    await page.getByRole("menu").waitFor({ state: "hidden" });
  };
  const seed = async (type) => {
    const seeded = await cdp.send("Runtime.evaluate", {
      expression: `window.seedClipboard(${JSON.stringify(type)})`, userGesture: true, awaitPromise: true,
    });
    assert.equal(seeded.exceptionDetails, undefined);
  };
  await seed("text");
  await choose("Paste");
  assert.deepEqual(await page.evaluate(() => window.probe), {
    webReads: 0, webWrites: 0, native: [["paste", "TEXTAREA"]], attached: [],
  }, "desktop context menu must dispatch a focused editing action without a web clipboard read");
  await page.waitForFunction(() => /粘贴文字/.test(document.querySelector("textarea").value));

  await seed("image");
  await choose("Paste");
  await page.waitForFunction(() => window.probe.attached.length > 0).catch(async error => {
    throw new Error(JSON.stringify(await page.evaluate(() => window.probe)), { cause: error });
  });
  await page.evaluate(() => { window.replayFilePaste = true; });
  await choose("Paste");
  assert.deepEqual(await page.evaluate(() => window.probe.attached.map(([name, mime]) => [name.endsWith(".png"), mime])), [
    [true, "image/png"], [false, "text/plain"],
  ]);
  await page.evaluate(() => { window.replayFilePaste = false; });
  for (const action of ["Copy", "Cut"]) {
    await input.click({ button: "right" });
    await page.getByRole("menu").getByText("Select all", { exact: true }).click();
    await choose(action);
  }
  assert.deepEqual(await page.evaluate(() => window.probe.native.slice(-2)), [["copy", "TEXTAREA"], ["cut", "TEXTAREA"]]);
  await page.waitForFunction(() => document.querySelector("textarea").value === "");
  await choose("Paste");
  await page.waitForFunction(() => /粘贴文字/.test(document.querySelector("textarea").value));
  assert.equal(await page.evaluate(() => window.probe.webWrites), 0);
  console.log("Desktop context-menu text, image, file, copy and cut replay passed");

  const menu = page.getByRole("menu");
  await page.getByRole("textbox", { name: "Editable field" }).click({ button: "right" });
  await menu.waitFor();
  assert.deepEqual(await menu.getByRole("button").allTextContents(), [
    "CutCtrl+X", "CopyCtrl+C", "PasteCtrl+V", "Select allCtrl+A",
  ]);
  await page.keyboard.press("Escape");
  await menu.waitFor({ state: "hidden" });

  async function openSelectedMenu(text) {
    const surface = page.getByText(text, { exact: true });
    const position = await surface.evaluate(element => {
      const selection = window.getSelection();
      selection.selectAllChildren(element);
      const textRect = selection.getRangeAt(0).getBoundingClientRect();
      const rect = element.getBoundingClientRect();
      return { x: textRect.left - rect.left + 5, y: textRect.top - rect.top + textRect.height / 2 };
    });
    await surface.click({ button: "right", position });
  }
  for (const text of ["Chat selection", "Code selection", "Output selection"]) {
    await openSelectedMenu(text);
    await menu.getByText("Copy", { exact: true }).waitFor();
    assert.equal(await menu.getByRole("button").count(), text === "Chat selection" ? 2 : 1);
    await menu.getByText("Copy", { exact: true }).click();
    await menu.waitFor({ state: "hidden" });
    assert.equal(await page.evaluate(() => window.readClipboard()), text);
  }
  await openSelectedMenu("Excluded text");
  assert.equal(await menu.count(), 0);
  await openSelectedMenu("Chat selection");
  await menu.getByRole("button", { name: "Quote in composer" }).click();
  await menu.waitFor({ state: "hidden" });
  await page.locator("[data-composer-selected-text-chip]").waitFor();
  await page.waitForFunction(() => document.activeElement?.matches("[data-vrcforge-composer-dropzone] textarea"));
  assert.equal(await page.evaluate(() => window.readClipboard()), "Output selection");
  await page.evaluate(() => window.getSelection().removeAllRanges());
  for (const surface of [page.getByRole("button", { name: "Ordinary button" }), page.locator("[data-empty-surface]")]) {
    await surface.click({ button: "right" });
    assert.equal(await menu.count(), 0);
  }
  console.log("Read-only context-menu selection copy and empty-surface suppression passed");

  const support = page.locator("[data-vrcforge-support-feedback]");
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await support.getByRole("button", { name: "Create redacted preview" }).click();
  await support.getByRole("button", { name: "Copy preview" }).click();
  await support.getByText("The preview could not be copied.", { exact: true }).waitFor();
  assert.deepEqual(errors, []);
  console.log("Support preview clipboard failure is shown in the app");
} finally {
  await browser?.close();
  server.close();
}
