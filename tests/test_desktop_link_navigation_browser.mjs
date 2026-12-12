import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createServer } from "node:http";
import { build } from "esbuild";
import { chromium } from "playwright";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const [theme, utilities] = await Promise.all([
  readFile("src/theme.css", "utf8"),
  postcss([tailwindcss]).process("@tailwind utilities;", { from: "src/styles.css" }),
]);

const bundle = await build({ stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
  import React from "react";
  import { createRoot } from "react-dom/client";
  import { ChatMarkdown } from "./src/components/chat/chat-markdown";
import { ChatResourceImageContext } from "./src/features/chat/media/chat-resource-image";
  import { AppTooltipLayer } from "./src/components/ui/app-tooltip";
  import { OpenChatLinkContext } from "./src/lib/chat-deep-link";
  import { installDesktopDropGuard } from "./src/lib/desktop-drop-guard";
  import { initializeI18n } from "./src/i18n";
  window.calls = [];
  if (!location.search) window.__TAURI_INTERNALS__ = { invoke: async (command, payload) => { window.calls.push({ command, payload }); } };
  installDesktopDropGuard();
  const body = [
    "[Browser reference](" + location.origin + "/reference)",
    "[Relative file](/reference)",
    "[Jump to note](#note)",
    '<span id="note">Local note</span>',
    "[PDF report](file:///D:/project/report.pdf)",
    "[Local chat](vrcforge://chat/fixture-chat)",
    "[Message anchor](vrcforge://chat/fixture-chat?msg=message-1)",
    "[New draft](vrcforge://new?project=project-1&prompt=%E4%B8%AD%E6%96%87%20prompt&from=fixture-chat)",
    "[Fork point](vrcforge://fork/fixture-chat?at=message-1)",
    "[External Codex chat](codex://threads/019f052c-5b66-7ad3-829b-825371654321)",
    "Invalid duplicate query: vrcforge://fork/fixture-chat?at=message-1&at=another",
    "Invalid Codex suffix: codex://threads/019f052c-5b66-7ad3-829b-825371654321?run=yes",
    "Invalid route suffix: vrcforge://newness",
  ].join("\\n\\n");
  initializeI18n().then(() => createRoot(document.getElementById("root")).render(
    <><AppTooltipLayer /><OpenChatLinkContext.Provider value={uri => window.calls.push({ command: "open-local-chat", uri })}>
      <ChatResourceImageContext.Provider value={{ endpoint: location.origin, chatId: "source-chat", projectPath: "D:/project", sessionId: "session", clientTurnId: "turn" }}>
        <ChatMarkdown text={body} />
      </ChatResourceImageContext.Provider>
    </OpenChatLinkContext.Provider></>
  ));
` }, bundle: true, write: false, platform: "browser", format: "iife", jsx: "automatic" });

const server = createServer((request, response) => {
  response.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
  response.end(request.url.startsWith("/reference") ? "Reference" : `<div id="root"></div><script>${bundle.outputFiles[0].text.replaceAll("</script", "<\\/script")}</script>`);
});
let browser;
try {
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  const origin = `http://127.0.0.1:${server.address().port}`;
  browser = await chromium.launch({ channel: process.platform === "win32" ? "msedge" : undefined, headless: true });
  const page = await browser.newPage();
  const popups = [];
  page.on("popup", popup => popups.push(popup));
  await page.goto(origin);
  const link = page.getByRole("link", { name: "Browser reference" });
  await page.addStyleTag({ content: `${theme}\n${utilities.css}` });
  const linkColors = await link.evaluate((element) => {
    const root = document.documentElement;
    const probe = document.createElement("span");
    probe.style.color = "hsl(var(--primary))";
    root.append(probe);
    root.style.setProperty("--vrcforge-custom-accent-h", "275");
    root.style.setProperty("--vrcforge-custom-accent-s", "60%");
    root.style.setProperty("--vrcforge-custom-accent-light-l", "42%");
    return ["sakura", "forest", "violet", "sunset", "custom"].map((palette) => {
      root.dataset.vrcforgePalette = palette;
      return [getComputedStyle(element).color, getComputedStyle(probe).color];
    });
  });
  assert.equal(new Set(linkColors.map(([actual]) => actual)).size, 5);
  for (const [actual, primary] of linkColors) assert.equal(actual, primary);
  const internalLink = page.getByRole("link", { name: "Local chat" });
  for (const token of ["text-primary", "underline", "decoration-primary/45", "underline-offset-2", "hover:decoration-primary"]) {
    assert.ok((await internalLink.getAttribute("class")).split(" ").includes(token), token);
  }
  assert.equal(await internalLink.evaluate(element => getComputedStyle(element).color), linkColors.at(-1)[0]);
  await link.hover();
  assert.equal(await link.getAttribute("data-app-tooltip"), origin + "/reference");
  const tooltip = page.locator(".app-tooltip[role=tooltip]");
  await tooltip.waitFor();
  assert.equal(await tooltip.textContent(), origin + "/reference");
  assert.equal(await tooltip.evaluate((element) => {
    const probe = document.createElement("span");
    probe.style.backgroundColor = "hsl(var(--popover))";
    document.body.append(probe);
    const matches = getComputedStyle(element).backgroundColor === getComputedStyle(probe).backgroundColor;
    probe.remove();
    return matches;
  }), true);
  await link.evaluate(node => node.click());
  assert.deepEqual(await page.evaluate(() => window.calls), [], "a synthetic click cannot open the external browser");
  for (const options of [{}, { button: "middle" }, { modifiers: ["Control"] }]) await link.click(options);
  await page.getByRole("link", { name: "Local chat" }).click({ button: "middle" });
  await page.getByRole("link", { name: "Message anchor" }).click();
  await page.getByRole("link", { name: "New draft" }).click();
  await page.getByRole("link", { name: "Fork point" }).click();
  await page.getByRole("link", { name: "External Codex chat" }).click();
  await page.getByRole("link", { name: "PDF report" }).click();
  assert.equal(await page.getByRole("link", { name: "Relative file" }).count(), 0);
  assert.equal(await page.locator('a[href^="vrcforge://fork/fixture-chat?at=message-1&at="]').count(), 0);
  assert.equal(await page.locator('a[href="codex://threads/019f052c-5b66-7ad3-829b-825371654321?run=yes"]').count(), 0);
  assert.equal(await page.locator('a[href="vrcforge://newness"]').count(), 0);
  assert.deepEqual(await page.evaluate(() => window.calls), [
    ...Array.from({ length: 3 }, () => ({ command: "open_chat_web_link", payload: { url: origin + "/reference" } })),
    ...[
      "vrcforge://chat/fixture-chat",
      "vrcforge://chat/fixture-chat?msg=message-1",
      "vrcforge://new?project=project-1&prompt=%E4%B8%AD%E6%96%87%20prompt&from=fixture-chat",
      "vrcforge://fork/fixture-chat?at=message-1",
    ].map(uri => ({ command: "open-local-chat", uri })),
    { command: "open_codex_chat_url", payload: { url: "codex://threads/019f052c-5b66-7ad3-829b-825371654321" } },
    { command: "open_chat_file", payload: { request: {
      path: "D:/project/report.pdf", chatId: "source-chat", projectPath: "D:/project", sessionId: "session", clientTurnId: "turn",
    } } },
  ]);
  assert.equal(popups.length, 0, "desktop links must never create a WebView popup");
  assert.equal(page.url(), origin + "/");
  const jump = page.getByRole("link", { name: "Jump to note" });
  const historyLength = await page.evaluate(() => history.length);
  await jump.click({ button: "middle" });
  await jump.click({ modifiers: ["Control"] });
  await jump.click();
  assert.equal(page.url(), origin + "/", "fragment clicks do not change the current URL");
  assert.equal(await page.evaluate(() => history.length), historyLength, "fragment clicks leave browser history untouched");
  assert.equal(popups.length, 0);

  const transfers = await page.evaluate(() => {
    const target = document.querySelector("#root");
    return ["text/uri-list", "Files", "text/plain"].map(type => {
      const dataTransfer = new DataTransfer();
      if (type === "Files") dataTransfer.items.add(new File(["fixture"], "report.pdf", { type: "application/pdf" }));
      else dataTransfer.setData(type, location.origin + "/reference");
      return ["dragover", "drop"].map(name => {
        const event = new DragEvent(name, { dataTransfer, bubbles: true, cancelable: true });
        target.dispatchEvent(event);
        return event.defaultPrevented;
      });
    });
  });
  assert.deepEqual(transfers, [[true, true], [true, true], [false, false]]);

  await page.goto(origin + "/?browser");
  const opened = page.waitForEvent("popup");
  await page.getByRole("link", { name: "Browser reference" }).click();
  assert.equal((await opened).url(), origin + "/reference", "browser mode retains ordinary external hyperlinks");
  console.log("PASS desktop Markdown URLs use system dispatch; deep links, fragments, PDF viewer and file/URL drop defaults retain their intended routing.");
} finally {
  await browser?.close();
  server.closeAllConnections();
  await new Promise(resolve => server.close(resolve));
}
