import assert from "node:assert/strict";
import { createServer } from "node:http";
import { readFile, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { createHash } from "node:crypto";
import { build } from "esbuild";

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const fixture = `
  import React from "react";
  import { flushSync } from "react-dom";
  import { createRoot } from "react-dom/client";
  import i18n from "i18next";
  import { initReactI18next } from "react-i18next";
  import en from "./src/locales/en-US.json";
  import { readChatAttachment, appendAttachmentSummary, serializeChatAttachments } from "./src/lib/conversation-utils";
  import { AttachmentStrip, Composer } from "./src/components/chat/composer";
  import { UserImageAttachments } from "./src/components/chat/conversation-card";
  await i18n.use(initReactI18next).init({ lng: "en-US", resources: { "en-US": { translation: en } } });
  const root = createRoot(document.getElementById("root"));
  window.replay = async ({ name, type, bytes }) => {
    const file = new File([new Uint8Array(bytes)], name, { type });
    const attachment = await readChatAttachment(file, i18n.t.bind(i18n));
    root.render(<><section data-card="normal"><AttachmentStrip attachments={[attachment]} /></section>
      <section data-card="compact"><AttachmentStrip attachments={[attachment]} compact /></section></>);
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    return { attachment, summary: appendAttachmentSummary("Read the attachment", [attachment], i18n.t.bind(i18n)),
      serialized: serializeChatAttachments([attachment])[0],
      normal: document.querySelector('[data-card="normal"]').textContent,
      compact: document.querySelector('[data-card="compact"]').textContent };
  };
  window.vaultPreview = (dataUrl) => {
    const image = {id:"screenshot",name:"reported-error.png",type:"image/png",size:68,payloadKind:"data_url",dataUrl,vaultPayloadHash:"stored-image"};
    const archive = {id:"archive",name:"reference.zip",type:"application/zip",size:120,payloadKind:"vault_file",payloadHash:"stored-archive"};
    root.render(<><section data-preview><UserImageAttachments attachments={[image]} /></section>
      <section data-card="normal"><AttachmentStrip attachments={[image,archive]} onRemove={()=>{window.removed=true}} /></section>
      <section data-card="compact"><AttachmentStrip attachments={[image,archive]} compact /></section></>);
  };
  window.legacySummary = () => appendAttachmentSummary("", [{id:"legacy",name:"old.pdf",type:"application/pdf",size:10,payloadKind:"data_url",dataUrl:"data:application/pdf;base64,JVBERg=="}], i18n.t.bind(i18n));
  function PasteFixture({ full, quoteCount, fileCount, reads }) {
    const [input, setInput] = React.useState("Existing draft");
    const [attachments, setAttachments] = React.useState([
      ...Array.from({ length: full ? 10 : fileCount }, (_, id) => ({
        id: "att-" + id, name: id === 0 ? "Selected text" : id + ".txt", size: 1, type: "text/plain", payloadKind: "text", text: "x",
      })),
      ...Array.from({ length: quoteCount }, (_, id) => ({
        id: "selection-" + id, name: "Selected text", size: 1, type: "text/plain", payloadKind: "text", text: "q",
      })),
    ]);
    return <Composer input={input} setInput={setInput} attachments={attachments}
      sending={false} onSubmit={() => {}} onSwitchMode={() => {}}
      onAttachFiles={files => {
        reads.push(Promise.all(Array.from(files, file => readChatAttachment(file, i18n.t.bind(i18n))))
          .then(next => {
            flushSync(() => setAttachments(current => [...current, ...next]));
            return serializeChatAttachments(next);
          }));
      }} />;
  }
  window.replayComposerPaste = async ({ text, includeFile = false, full = false, quoteCount = 0, fileCount = 0 }) => {
    const host = document.body.appendChild(document.createElement("div"));
    const composer = createRoot(host);
    const reads = [];
    try {
      flushSync(() => composer.render(<PasteFixture full={full} quoteCount={quoteCount} fileCount={fileCount} reads={reads} />));
      const input = host.querySelector("textarea");
      const clipboard = new DataTransfer();
      clipboard.setData("text/plain", text);
      if (includeFile) clipboard.items.add(new File(["existing file"], "notes.txt", { type: "text/plain" }));
      const event = new ClipboardEvent("paste", { clipboardData: clipboard, bubbles: true, cancelable: true });
      input.dispatchEvent(event);
      const attachments = (await Promise.all(reads)).flat();
      return { intercepted: event.defaultPrevented, draft: input.value, attachments,
        displayed: host.textContent.includes("Pasted text.txt") };
    } finally {
      flushSync(() => composer.unmount());
      host.remove();
    }
  };
  window.replayNativeDrop = async () => {
    const host = document.body.appendChild(document.createElement("div"));
    const composer = createRoot(host);
    const callbacks = new Map();
    const listeners = new Map();
    const pending = [];
    const accepted = [];
    const settle = () => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    let paused = true;
    let nextId = 0;
    window.__TAURI_INTERNALS__ = {
      metadata: {currentWindow: {label: "main"}, currentWebview: {label: "main"}},
      transformCallback(callback) {
        const id = ++nextId;
        callbacks.set(id, callback);
        return id;
      },
      convertFileSrc: () => location.origin + "/sample.png",
      invoke(command, args) {
        if (command === "plugin:event|listen") {
          return new Promise(resolve => {
            const register = () => {
              listeners.set(args.handler, args.event);
              resolve(args.handler);
            };
            if (paused) pending.push(register);
            else register();
          });
        }
        if (command === "plugin:event|unlisten") return Promise.resolve();
        throw new Error("Unexpected Tauri command " + command);
      },
    };
    window.__TAURI_EVENT_PLUGIN_INTERNALS__ = {
      unregisterListener(_event, id) { listeners.delete(id); },
    };
    try {
      for (let version = 0; version < 8; version += 1) {
        flushSync(() => composer.render(<React.StrictMode><Composer input={String(version)} setInput={() => {}}
          sending={false} onSubmit={() => {}} onSwitchMode={() => {}}
          onAttachFiles={files => accepted.push([version, ...Array.from(files, file => file.name)])} /></React.StrictMode>));
      }
      paused = false;
      pending.forEach(register => register());
      await settle();
      const form = host.querySelector("form");
      const {x, y, right} = form.getBoundingClientRect();
      const inside = {x: (x + 10) * devicePixelRatio, y: (y + 10) * devicePixelRatio};
      const outside = {x: (right + 10) * devicePixelRatio, y: inside.y};
      const paths = ["/fixture/Reference.png"];
      const emit = async (kind, payload) => {
        const event = "tauri://drag-" + kind;
        for (const [id, name] of listeners) {
          if (name === event) callbacks.get(id)({event, payload});
        }
        await settle();
        return form.classList.contains("ring-primary/35");
      };
      const highlights = [
        await emit("enter", {paths, position: outside}),
        await emit("over", {position: inside}),
        await emit("over", {position: outside}),
        await emit("over", {position: inside}),
        await emit("leave", {}),
        await emit("enter", {paths, position: inside}),
        await emit("drop", {paths, position: outside}),
        await emit("enter", {paths, position: inside}),
        await emit("drop", {paths, position: inside}),
      ];
      const drops = [...listeners].filter(([, event]) => event === "tauri://drag-drop");
      const deadline = performance.now() + 3000;
      while (accepted.length < drops.length && performance.now() < deadline) await settle();
      flushSync(() => composer.unmount());
      await settle();
      return {highlights, dropListeners: drops.length, accepted, listenersAfterUnmount: listeners.size};
    } finally {
      delete window.__TAURI_INTERNALS__;
      delete window.__TAURI_EVENT_PLUGIN_INTERNALS__;
      host.remove();
    }
  };
`;
const bundle = await build({ stdin: { resolveDir: process.cwd(), loader: "tsx", contents: fixture }, bundle: true,
  write: false, format: "esm", jsx: "automatic", define: { "process.env.NODE_ENV": '"test"' } });
const server = createServer((req, res) => {
  if (req.url === "/fixture.js") { res.setHeader("Content-Type", "text/javascript"); res.end(bundle.outputFiles[0].text); }
  else if (req.url === "/") { res.setHeader("Content-Type", "text/html"); res.end('<div id="root"></div><script type="module" src="/fixture.js"></script>'); }
  else if (req.url === "/sample.png") { res.setHeader("Content-Type", "image/png"); res.end(png); }
  else { res.statusCode = 404; res.end(); }
});
await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
const pdf = process.env.VRCFORGE_ATTACHMENT_PDF ? await readFile(process.env.VRCFORGE_ATTACHMENT_PDF) : Buffer.from("%PDF-1.7\nfixture: no document parser is exercised");
const png = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j9t0AAAAASUVORK5CYII=", "base64");
const validZip = Buffer.from("UEsDBBQAAAAAAF0yVF2dKsMdEAAAABAAAAAIAAAAbm90ZS50eHRyZWFkYWJsZSBmaXh0dXJlUEsBAhQAFAAAAAAAXTJUXZ0qwx0QAAAAEAAAAAgAAAAAAAAAAAAAAIABAAAAAG5vdGUudHh0UEsFBgAAAAABAAEANgAAADYAAAAAAA==", "base64");
const validWav = Buffer.from("UklGRigAAABXQVZFZm10IBAAAAABAAEAQB8AAIA+AAACABAAZGF0YQQAAAAAAAEA", "base64");
const cases = [
  ["sample.json", "application/json", Buffer.from('{"body":"JSON_SENTINEL"}'), "text"],
  ["structured.json", "application/ld+json", Buffer.from('{"body":"JSON_SENTINEL"}'), "text"],
  ["small.txt", "text/plain", Buffer.from("plain text body"), "text"],
  ["chinese.txt", "text/plain", Buffer.from("中文正文\n第二行，保留原值。"), "text"],
  ["chinese.json", "application/json", Buffer.from('{"说明":"中文原值"}'), "text"],
  ["zip-mislabeled.txt", "text/plain", validZip, "metadata"],
  ["wav-mislabeled.txt", "text/plain", validWav, "metadata"],
  ["invalid.json", "application/json", Buffer.from([0x7b, 0x22, 0x78, 0x22, 0x3a, 0x22, 0xff, 0x22, 0x7d]), "metadata"],
  ["nul.json", "application/json", Buffer.from('{"x":"a\u0000b"}'), "metadata"],
  ["at-limit.txt", "text/plain", Buffer.alloc(512 * 1024, 65), "text"],
  ["large.txt", "text/plain", Buffer.alloc(512 * 1024 + 1, 65), "metadata"],
  ["author-license.pdf", "application/pdf", pdf, "metadata"],
  ["report.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", Buffer.from("PK\x03\x04fixture"), "metadata"],
  ["voice.mp3", "audio/mpeg", Buffer.from("ID3fixture"), "metadata"],
  ["unknown.bin", "", Buffer.from("unknown bytes"), "metadata"],
  ["pixel.png", "image/png", png, "data_url"],
  ["oversized.png", "image/png", Buffer.alloc(4 * 1024 * 1024 + 1), "metadata"],
];
let browser;
const rows = [], failures = [];
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage({ deviceScaleFactor: 2 });
  await page.goto(`http://127.0.0.1:${server.address().port}/`);
  await page.waitForFunction(() => typeof window.replay === "function");
  assert.deepEqual(await page.evaluate(() => window.replayNativeDrop()), {
    highlights: [false, true, false, true, false, true, false, true, false],
    dropListeners: 1, accepted: [[7, "Reference.png"]], listenersAfterUnmount: 0,
  });
  const paste = (text, options = {}) => page.evaluate(
    (args) => window.replayComposerPaste(args), { text, ...options },
  );
  const pasteBoundary = "😀".repeat(1000);
  const longPaste = "first line\r\n" + pasteBoundary + "\nlast line  ";
  const pasted = await paste(longPaste);
  assert.equal(pasted.intercepted, true, "long text becomes a file instead of filling the input");
  assert.equal(pasted.draft, "Existing draft");
  assert.equal(pasted.displayed, true);
  assert.equal(pasted.attachments.length, 1);
  assert.equal(pasted.attachments[0].payloadKind, "text");
  assert.equal(pasted.attachments[0].text, longPaste, "serialized attachment retains line endings and complete text");
  const lastFile = await paste(longPaste, { fileCount: 9, quoteCount: 5 });
  assert.equal(lastFile.intercepted, true, "the tenth file slot is available even with five quotes");
  assert.equal(lastFile.attachments.length, 1);
  for (const [text, options] of [["short paste"], [pasteBoundary], [longPaste, { full: true, quoteCount: 5 }],
      ["x".repeat(512 * 1024 + 1)]]) {
    const ordinary = await paste(text, options);
    assert.equal(ordinary.intercepted, false, "browser insert stays available for text outside automatic conversion");
    assert.deepEqual(ordinary.attachments, []);
  }
  const mixed = await paste(longPaste, { includeFile: true });
  assert.equal(mixed.intercepted, true);
  assert.deepEqual(mixed.attachments.map(({ name, text }) => ({ name, text })), [{
    name: "notes.txt", text: "existing file",
  }]);
  for (const [name, type, bytes, expected] of cases) {
    const result = await page.evaluate(args => window.replay(args), {name, type, bytes: [...bytes]});
    const { attachment, summary, serialized, normal, compact } = result;
    const errors = [];
    if (attachment.payloadKind !== expected) errors.push(`payloadKind=${attachment.payloadKind}, expected ${expected}`);
    if (expected === "text" && (serialized.text !== bytes.toString("utf8") || attachment.dataUrl)) errors.push("text body missing or sent as data URL");
    if (expected === "metadata") {
      if (attachment.text !== undefined || attachment.dataUrl !== undefined) errors.push("unsupported body retained as inline payload");
      if (!attachment.error) errors.push("missing honest capability/limit reason");
      if (!normal.includes(attachment.error || "__missing__") || !compact.includes(attachment.error || "__missing__")) errors.push("reason absent from real AttachmentStrip normal/compact cards");
      if (!/not (parsed|provided)|metadata|file information/i.test(summary)) errors.push("summary claims body capability");
    }
    if (expected === "data_url" && !serialized.dataUrl?.startsWith("data:image/png;base64,")) errors.push("image pixel payload lost");
    if (errors.length) failures.push({name, errors});
    rows.push({name, type, bytes: bytes.length, sha256: createHash("sha256").update(bytes).digest("hex"),
      expected, payloadKind: attachment.payloadKind, textBytes: attachment.text === undefined ? null : Buffer.byteLength(attachment.text),
      hasDataUrl: Boolean(attachment.dataUrl), error: attachment.error || null, normal, compact, summary, errors});
  }
  await page.evaluate(dataUrl=>window.vaultPreview(dataUrl), `data:image/png;base64,${png.toString("base64")}`);
  await page.locator('[data-preview] img').waitFor();
  assert.equal(await page.getByRole("button", {name:"Import to project",exact:true}).count(),0);
  assert.equal(await page.locator('[data-card="normal"] img').count(),1);
  assert.ok((await page.locator('[data-card="compact"]').textContent()).includes("reference.zip"));
  await page.locator('[data-preview] button').click();
  await page.getByRole("dialog").waitFor();
  assert.equal(await page.getByRole("dialog").locator('img').count(),1);
  await page.keyboard.press("Escape");
  await page.getByRole("dialog").waitFor({state:"detached"});
  await page.locator('[data-card="normal"]').getByRole("button",{name:"Remove",exact:true}).first().click();
  assert.equal(await page.evaluate(()=>window.removed),true);
  const legacySummary = await page.evaluate(() => window.legacySummary());
  if (/payload attached/i.test(legacySummary)) failures.push({name:"legacy non-image data URL",errors:["summary still claims payload attached"]});
  const report = {method:"Real browser File/Blob/FileReader and actual AttachmentStrip; no model or backend request.", actualPdf: Boolean(process.env.VRCFORGE_ATTACHMENT_PDF), rows, legacySummary, failures};
  if (process.env.VRCFORGE_ATTACHMENT_REPLAY_OUTPUT) await writeFile(process.env.VRCFORGE_ATTACHMENT_REPLAY_OUTPUT, JSON.stringify(report, null, 2));
  assert.deepEqual(failures, []);
  console.log(`PASS ${rows.length} actual browser attachment cases, legacy summary, normal/compact cards`);
} finally {
  await browser?.close();
  await new Promise(resolve => server.close(resolve));
}
