import assert from "node:assert/strict";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, general, history as savedChat, openWorkspace } from "./test_sidebar_project_navigation_ui.mjs";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
import React, {useRef,useState} from "react";
import {createRoot} from "react-dom/client";
import {useComposerDraft} from "./src/hooks/use-composer-draft";
import {isUnstartedChat} from "./src/lib/chat-thread";
import {submitComposerTurn} from "./src/features/chat/turns/submit-composer-turn";
function Fixture() {
  const initial = new URLSearchParams(location.search).get("chat") ?? "a";
  const [activeChatId,setChatId] = useState(initial);
  const [activeProjectPath,setProject] = useState("D:/project/a");
  const [pendingReplyQuestionId,setQuestion] = useState("");
  const chats = useRef(new Map(["a","b"].map(id=>[id,{id,sessionId:id,items:[]}]))).current;
  const nextChatId = useRef(0);
  const getChatById = id => chats.get(id);
  const activeChat = getChatById(activeChatId);
  const {input,setInput,attachments,setAttachments,read,beginSubmission} = useComposerDraft(
    activeChatId, activeProjectPath, !activeChat || !isUnstartedChat(activeChat), pendingReplyQuestionId
  );
  function ensureActiveChat() {
    if (activeChatId) return activeChatId;
    const id = "new-chat-" + (++nextChatId.current);
    chats.set(id,{id,sessionId:"",items:[]});
    setChatId(id);
    return id;
  }
  window.submit = () => {
    const draft = read();
    const ownerChatId = ensureActiveChat();
    return void submitComposerTurn({
      ownerChatId, owner: getChatById(ownerChatId), deliveryMode: "queue",
      message: draft.input, attachments: draft.attachments,
    }, {
      getChatById, finishSubmission: beginSubmission(draft),
      reportFailure: error => { throw error; },
      submitTurn: turn => new Promise(resolve => {
        window.lastTurn = turn;
        window.start = () => { getChatById(turn.chatId).sessionId = "runtime-session"; setProject("D:/project/A"); };
        window.finish = resolve;
      }),
    });
  };
  window.select = (id, project="D:/project/a")=>{setChatId(id);setProject(project);};
  window.attach = id=>setAttachments([{id}]);
  window.questionMode = setQuestion;
  return <>
    <textarea aria-label="Draft" value={input} onChange={e=>setInput(e.target.value)}/>
    <output id="attachments">{attachments.map(a=>a.id).join(",")}</output></>;
}
createRoot(document.getElementById("root")).render(<Fixture/>);
` },
  bundle: true, write: false, format: "esm", jsx: "automatic",
});

const server = createServer((req, res) => {
  if (req.url === "/fixture.js") {
    res.setHeader("Content-Type", "text/javascript");
    res.end(bundle.outputFiles[0].text);
  } else res.end('<div id="root"></div><script type="module" src="/fixture.js"></script>');
});
await new Promise(resolve=>server.listen(0, "127.0.0.1", resolve));
let browser;
try {
  browser = await chromium.launch({headless:true,channel:process.env.VRCFORGE_BROWSER_CHANNEL || "msedge"});
  const context = await browser.newContext();
  let page = await context.newPage();
  const url = `http://127.0.0.1:${server.address().port}`;
  const draft = () => page.getByRole("textbox", {name:"Draft"});
  const expectDraft = async text => {
    await page.waitForFunction(value=>document.querySelector("textarea")?.value===value, text);
    assert.equal(await draft().inputValue(), text);
  };
  await page.goto(url);
  await draft().fill("A 继续改模");
  await page.evaluate(()=>{window.attach("a");window.select("b");});
  await expectDraft("");
  assert.equal(await page.locator("#attachments").textContent(), "");
  await draft().fill("B 的输入");
  await page.evaluate(()=>window.questionMode("question-1"));
  await expectDraft("");
  await draft().fill("给问题的草稿");
  await page.evaluate(()=>{window.attach("question-attachment");window.questionMode("");});
  await expectDraft("B 的输入");
  assert.equal(await page.locator("#attachments").textContent(), "");
  await page.evaluate(()=>window.questionMode("question-1"));
  await expectDraft("给问题的草稿");
  assert.equal(await page.locator("#attachments").textContent(), "question-attachment");
  await page.evaluate(()=>{window.questionMode("");window.select("a");});
  await expectDraft("A 继续改模");
  assert.equal(await page.locator("#attachments").textContent(), "a");
  await page.evaluate(()=>window.submit());
  await expectDraft("");
  assert.equal(await page.evaluate(()=>window.lastTurn.text), "A 继续改模");
  await page.evaluate(()=>window.select("b"));
  await expectDraft("B 的输入");
  await page.close();
  page = await context.newPage();
  await page.goto(url);
  await expectDraft("A 继续改模");
  assert.equal(await page.evaluate(()=>window.lastTurn), undefined, "restoring a draft never sends it");

  await page.evaluate(()=>window.submit());
  await expectDraft("");
  await draft().fill("A 的下一条");
  await page.evaluate(()=>window.select("b"));
  await expectDraft("B 的输入");
  await page.evaluate(()=>window.finish("not_accepted"));
  await page.evaluate(()=>window.select("a"));
  await expectDraft("A 的下一条");
  await page.evaluate(()=>window.submit());
  await expectDraft("");
  await page.evaluate(()=>window.finish("started"));
  await page.reload();
  await expectDraft("");

  await page.evaluate(()=>window.select(""));
  await draft().fill("未开始的项目对话");
  await page.evaluate(()=>window.select("", "D:/project/b"));
  await expectDraft("");
  await page.evaluate(()=>window.select("", ["d:", "project", "a"].join(String.fromCharCode(92))));
  await expectDraft("未开始的项目对话");
  await page.evaluate(()=>window.submit());
  await expectDraft("");
  assert.equal(await page.evaluate(()=>window.lastTurn.chatId), "new-chat-1");
  await page.evaluate(()=>window.start());
  await page.evaluate(()=>window.finish("not_accepted"));
  await expectDraft("未开始的项目对话");
  await page.evaluate(()=>window.select(""));
  await expectDraft("");
  await draft().fill("新对话第一条");
  await page.evaluate(()=>window.submit());
  await expectDraft("");
  await draft().fill("启动时继续写下一条");
  await page.evaluate(()=>window.start());
  await expectDraft("启动时继续写下一条");
  await page.evaluate(()=>window.finish("started"));
  await page.evaluate(()=>window.select(""));
  await expectDraft("");
  await page.evaluate(()=>window.select("new-chat-2"));
  await expectDraft("启动时继续写下一条");

  const cdp = await context.newCDPSession(page);
  const crashed = page.waitForEvent("crash");
  void cdp.send("Page.crash").catch(()=>{});
  await crashed;
  await page.close();
  page = await context.newPage();
  await page.goto(url + "/?chat=new-chat-2");
  await expectDraft("启动时继续写下一条");
  assert.equal(await page.evaluate(()=>window.lastTurn), undefined);
  console.log("PASS: independent drafts, question scope, crash recovery and first-session transition.");
} finally {
  await browser?.close();
  server.closeAllConnections();
  await new Promise(resolve=>server.close(resolve));
}

const fixture = await createStartupBrowserFixture();
try {
  const pressure = savedChat("pressure", general, {
    compaction: { generation: "receipt", status: "applied", pressure: true, afterTokens: 8500000, contextLimit: 10000000 },
    items: [
      { id: "human", type: "user", text: "  verbatim original  " },
      { id: "relay", type: "user", text: "automated relay", forwardedByAgent: true },
    ],
  });
  const longChat = savedChat("scroll", general, { items: [
    ...Array.from({ length: 34 }, (_, i) => ({ id: "earlier-" + i, type: "user", text: "Earlier entry " + i })),
    { id: "quote", type: "user", text: "Selected passage" },
  ] });
  const { page, requests, errors, composer } = await openWorkspace(fixture.openStartup, {
    chats: [pressure, longChat], customProjects: [general],
  });
  await page.locator('[data-vrcforge-chat-id="pressure"]').click();
  await page.getByRole("button", { name: en.compact.newWithHumanHandoff }).click();
  const source = page.locator("[data-chat-handoff-source] a");
  assert.equal(await source.getAttribute("href"), "vrcforge://chat/pressure");
  assert.equal(await composer.inputValue(), "  verbatim original  ");
  assert.ok(await page.locator("header").first().getByText(general.name, { exact: true }).isVisible());
  assert.equal(requests.some(({ path }) => path === "/api/app/agent/message"), false);

  const handoff = page.waitForRequest("**/api/app/agent/message");
  await composer.press("Enter");
  const first = (await handoff).postDataJSON();
  assert.equal(first.projectType, general.projectType);
  assert.equal(first.projectPath, general.path);
  assert.notEqual(first.chatId, pressure.id);
  assert.equal(first.message, "verbatim original");
  await page.locator('[data-vrcforge-chat-id="scroll"]').click();
  const passage = page.getByText("Selected passage", { exact: true }).first();
  await passage.evaluate(element => {
    const range = document.createRange();
    range.selectNodeContents(element);
    window.getSelection().removeAllRanges();
    window.getSelection().addRange(range);
    element.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
  });
  await page.getByRole("button", { name: en.contextMenu.addToChat }).click();
  await composer.fill("Handwritten message");
  const history = page.locator("[data-chat-history-scroll]");
  assert.ok(await history.evaluate(node => node.scrollHeight > node.clientHeight + 200));
  await history.evaluate(node => { node.scrollTop = 100; });
  await page.getByRole("button", { name: en.chat.scrollToBottom }).waitFor();
  const dispatched = page.waitForRequest("**/api/app/agent/message");
  await composer.press("Enter");
  const body = (await dispatched).postDataJSON();
  assert.equal(body.chatId, "scroll");
  assert.equal(body.projectType, "general");
  assert.equal(body.projectPath, general.path);
  assert.equal(body.message.split("\n")[0], "Handwritten message");
  assert.ok(!body.message.includes("Selected passage"));
  assert.deepEqual(body.attachments.map(file => file.text), ["Selected passage"]);
  assert.equal(requests.some(({ path }) => path === "/api/app/session-handoff/consume"), false);
  const sent = history.getByText("Handwritten message", { exact: true }).first();
  await sent.waitFor();
  await page.waitForFunction(() => {
    const history = document.querySelector("[data-chat-history-scroll]");
    return history.scrollHeight - history.scrollTop - history.clientHeight <= 2;
  });
  assert.ok(await sent.evaluate(node => {
    const rect = node.getBoundingClientRect(), viewport = node.closest("[data-chat-history-scroll]").getBoundingClientRect();
    return rect.bottom <= viewport.bottom + 1 && rect.top >= viewport.top - 1;
  }), "manual send must reveal the outgoing message while reading history");
  assert.deepEqual(errors, []);
  console.log("PASS: real pressure handoff, selected quote, manual send and scroll to the outgoing message.");
} finally {
  await fixture.close();
}
