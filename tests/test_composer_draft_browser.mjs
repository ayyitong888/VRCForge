import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const app = readFileSync("src/App.tsx", "utf8");
const handoffStart = app.indexOf("  const handoffSourceId = useRef(activeChatId);");
const handoff = app.slice(handoffStart, app.indexOf("  async function compactChat()", handoffStart));
const submit = app.slice(app.indexOf("  async function submitMessage("), app.indexOf("  function handleConversationMouseUp("));
assert.match(app, /useComposerDraft\(\s*activeChatId,\s*activeProjectPath,\s*activeChatId === linkedDraftChatId \|\| !activeChat \|\| !isUnstartedChat\(activeChat\),/);
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
import React, {useRef,useState} from "react";
import {createRoot} from "react-dom/client";
import {useComposerDraft} from "./src/hooks/use-composer-draft";
import {useConversationScroll} from "./src/hooks/use-conversation-scroll";
import {isUnstartedChat} from "./src/lib/chat-thread";
import {buildChatHistory} from "./src/lib/conversation-utils";
import {useComposerAttachments} from "./src/hooks/use-composer-attachments";
import {submitComposerTurn} from "./src/features/chat/turns/submit-composer-turn";
import {useChatRunController} from "./src/features/chat/turns/use-chat-run-controller";
function Fixture() {
  const initial = new URLSearchParams(location.search).get("chat") ?? "a";
  const [activeChatId,setChatId] = useState(initial);
  const endRef = useRef(null);
  const conversationScroll = useConversationScroll({chatKey:activeChatId, endRef});
  const [posted,setPosted] = useState(null);
  const [activeProjectPath,setProject] = useState("D:/project/a");
  const [pendingReplyQuestionId,setQuestion] = useState("");
  const chats = useRef(new Map(["a","b"].map(id=>[id,{id,sessionId:id,items:[]}]))).current;
  const nextChatId = useRef(0);
  const getChatById = id => chats.get(id);
  const activeChat = getChatById(activeChatId);
  const {scope,reserveAttachmentAppend,input,setInput,attachments,setAttachments,read,beginSubmission,seedNewConversationDraft,unityCaptureRequested} = useComposerDraft(
    activeChatId, activeProjectPath, !activeChat || !isUnstartedChat(activeChat), pendingReplyQuestionId
  );
  const readComposerDraft = read;
  const readComposerInput = () => read().input;
  const readComposerAttachments = () => read().attachments;
  const displayChat = {id:activeChatId,projectPath:activeProjectPath,projectType:"general",items:[
    {id:"human",type:"user",text:"  verbatim original  "},
    {id:"relay",type:"user",text:"automated relay",forwardedByAgent:true},
  ]};
  const t = key=>key, activeProjectType = "general";
  const theme = "light", resolveComputerUseAccentHex = () => undefined;
  const setDraftHandoffSource = source => {window.handoffSource = source;};
  const newConversation = (path, type) => {setChatId("");setProject(path);window.newProjectType=type;};
  const readContextChat = async () => displayChat;
  const reportChatSaveError = error => { throw error; };
  ${handoff}
  window.handoff = openNewConversationWithHandoff;
  const activeChatPending = false, chatAvailable = true;
  const setError = ()=>{}, setChatRunError = ()=>{};
  const activateWorkspace = ()=>{};
  const {addQuote, hasPendingFiles, validateMessageAttachmentCounts} = useComposerAttachments({
    scope, reserveAttachmentAppend, setAttachments, readComposerAttachments, activeChatId,
  });
  window.quote = addQuote;
  const beginPredictionSubmission = () => () => () => {};
  const loadChatOwner = async (id) => getChatById(id);
  const sessionHandoff = {consume: async()=>({context:{promptPrefix:"HARNESS HANDOFF TEST DATA"}})};
  const resolveContextLimit = ()=>({known:false}), providerSnapshot = {}, currentModelInfo = null, apiConfig = null;
  function ensureActiveChat() {
    if (activeChatId) return activeChatId;
    const id = "new-chat-" + (++nextChatId.current);
    chats.set(id,{id,sessionId:"",items:[]});
    setChatId(id);
    return id;
  }
  const noop = () => {};
  const {runTurnNow} = useChatRunController({
    endpoint: location.origin, runtimeConnected: true, ensureActiveChat, getChatById,
    updateChat: (id, change) => chats.set(id, change(chats.get(id))),
    touchChat: value => value, refresh: noop, refreshRuntimeRuns: noop, refreshBackgroundGoals: noop,
    persistChatsNow: async () => {}, setError, handleRuntimeSessionFailure: setError, reportChatSaveError,
  });
  function submitTurn(turn) {
    window.lastTurn = turn;
    setPosted(turn);
    if (window.captureRequest) return runTurnNow(turn.chatId, turn).then(ok => ok ? "started" : "not_accepted");
    return new Promise(resolve=>{
      window.start = ()=>{getChatById(turn.chatId).sessionId="runtime-session";setProject("D:/project/A");};
      window.finish = resolve;
    });
  }
  ${submit}
  window.select = (id, project="D:/project/a")=>{setChatId(id);setProject(project);};
  window.submit = ()=>void submitMessage();
  window.attach = id=>setAttachments([{id}]);
  window.questionMode = setQuestion;
  return <><div data-chat-history-scroll data-pinned={conversationScroll.pinned} style={{height:120,overflowY:"auto"}}
      onScroll={event=>conversationScroll.onScroll(event.currentTarget)}>
      <div data-conversation-item-id="previous" style={{height:3000}}/>
      {posted?.chatId === activeChatId && <div id="sent">{posted.text}</div>}
      <div ref={endRef}/>
    </div>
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
  const history = page.locator("[data-chat-history-scroll]");
  await history.evaluate(node=>{node.scrollTop=100;});
  await page.waitForSelector('[data-pinned="false"]');
  await page.evaluate(()=>window.submit());
  await expectDraft("");
  assert.ok(await page.locator("#sent").evaluate(row=>row.getBoundingClientRect().bottom <= row.parentElement.getBoundingClientRect().bottom + 1),
    "a manual send reveals the outgoing message even while reading a long previous turn");
  assert.equal(await page.evaluate(()=>window.lastTurn.text), "A 继续改模", "handoff data does not enter the submitted composer text");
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
  await page.evaluate(()=>{window.select("a","D:/project/pressure");});
  await expectDraft("");
  await page.evaluate(()=>window.handoff());
  await expectDraft("  verbatim original  ");
  assert.deepEqual(await page.evaluate(()=>window.handoffSource), {chatId:"a",projectPath:"D:/project/pressure"});
  assert.equal(await page.evaluate(()=>window.newProjectType), "general");
  assert.equal(await page.evaluate(()=>window.lastTurn), undefined, "handoff creates a draft without sending");
  const requests = [];
  await page.route("**/api/app/agent/message", async route => {
    requests.push(route.request().postDataJSON());
    await route.fulfill({ json: {ok: true} });
  });
  await draft().fill("Handwritten message");
  const response = page.waitForResponse(r => r.url().endsWith("/api/app/agent/message"));
  await page.evaluate(()=>{window.captureRequest=true; window.quote("Selected passage"); window.submit();});
  await response;
  assert.equal(await page.evaluate(() => window.lastTurn.text), "Handwritten message");
  assert.ok(!requests[0].message.includes("Selected passage"), "attachment metadata must not inline the passage");
  assert.deepEqual(requests.map(body => [body.message.split("\n")[0], body.attachments.map(file => file.text)]),
    [["Handwritten message", ["Selected passage"]]], "quote travels exactly once as an attachment, outside the handwritten body");
  console.log("PASS composer draft: independent chats and project scratch, reopen, send outcome, newer text and first-session transition");
} finally {
  await browser?.close();
  server.closeAllConnections();
  await new Promise(resolve=>server.close(resolve));
}
