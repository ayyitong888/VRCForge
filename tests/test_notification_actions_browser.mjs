import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { build } from "esbuild";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const mocks = {
  "../../lib/notification-sound-delivery": "export async function playNotificationSoundOnce(){return true}",
  "@tauri-apps/api/event": `export async function listen(name,fn) {
    calls.push(["listen",name]); listeners[name]=fn; return ()=>delete listeners[name];
  }`,
  "../../hooks/use-goal-wake": "export function useGoalWake(){}",
  "../../lib/api": `
    export async function fetchAgentApprovals() { return {approvals:window.authority}; }
    export async function fetchAgentQuestions() { throw Error("unexpected read"); }
    export async function fetchAgentGoalBackgroundState() { return {unread:[window.delivery],recent:[window.delivery]}; }
    export async function acknowledgeAgentGoalBackgroundState(_,body) {
      calls.push(["ack",body]); return {unread:[{...window.delivery,toastSentRevision:window.delivery.revision}]};
    }
  `,
};
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { useApprovalNotifications } from "./src/features/attention/use-approval-notifications";
    import { useNotificationActions } from "./src/features/attention/use-notification-actions";
    import { useBackgroundGoalRuns } from "./src/features/attention/use-background-goal-runs";

    import i18n from "i18next";
    import { initReactI18next } from "react-i18next";
    import en from "./src/locales/en-US.json";
    await i18n.use(initReactI18next).init({ lng: "en", resources: { en: { translation: en } } });
    window.calls = [];
    window.notifications = [];
    const registerInterval = window.setInterval.bind(window);
    window.setInterval = (callback, ms, ...args) => {
      if (ms === 30000) window.pollGoals = callback;
      return registerInterval(callback, ms, ...args);
    };
    window.listeners = {};
    window.__TAURI_INTERNALS__ = { invoke: async (cmd, args) => {
      if (cmd === "show_approval_notification") window.notifications.push(args.request);
      calls.push([cmd, args.request.approvalId]);
    } };
    const chats = ["A", "B"].map(id => ({ id, sessionId:id, items:[] }));
    const approvals = [
      { id: "A", status: "pending", preview: { command: "run PRIVATE-COMMAND", cwd: "C:/PRIVATE-LOCATION" } },
      { id: "B", status: "pending", targetTool: "vrcforge_unknown_write",
        taskContext: { objective: "PRIVATE-GOAL" }, projectRoot: "C:/PRIVATE-PROJECT" },
    ];
    const question = {questionId:"Q",sessionId:"B",status:"pending"};
    const fail = error => calls.push(["error", String(error)]);
    window.authority = approvals;
    window.delivery = {deliveryId:"goal",chatId:"B",revision:3,status:"failed"};
    document.hasFocus = () => false;
    function Fixture() {
      const [view, select] = useState("A");
      const [snapshot, update] = useState(approvals);
      window.select = select;
      window.update = update;
      useApprovalNotifications(snapshot, snapshot ?? [], fail);
      useNotificationActions("fixture", {
        sidebarChats:chats, activityOwners:chats, agentQuestions:[question],
        openQuestionReview:(chat,id) => calls.push(["question",chat.id,id]),
        upsertAgentQuestion:q => calls.push(["upsert",q.status]),
        applyApprovals:items => calls.push(["snapshot",items.length]),
        openPendingApprovalOwner:item => { calls.push(["approval",item.id]); return true; },
        actionErrorMessage:key => key, setError:fail,
      });
      useBackgroundGoalRuns({endpoint:"fixture",runtimeConnected:true,activeChatId:"B",ownerChatVisible:view==="B",
        notificationsEnabled:true,refreshSignal:0,chatAvailable:false});
      return <div>{view}:{snapshot?.length ?? "unknown"}</div>;
    }
    const root = createRoot(document.getElementById("root"));
    window.dispose = () => root.unmount();
    root.render(<Fixture/>);
  ` }, bundle:true, format:"esm", write:false, jsx:"automatic", plugins:[{name:"desktop",setup(b) {
    b.onResolve({filter:/.*/},args=>Object.hasOwn(mocks,args.path)?{path:args.path,namespace:"fixture"}:undefined);
    b.onLoad({filter:/.*/,namespace:"fixture"},args=>({contents:mocks[args.path]}));
  }}],
});
const browser = await chromium.launch({headless:true,channel:process.env.VRCFORGE_BROWSER_CHANNEL || "msedge"});
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(6000);
  page.on("pageerror",error => console.error(error));
  await page.route("http://127.0.0.1/**",route=>route.fulfill({contentType:"text/html",body:'<div id="root"></div>'}));
  await page.goto("http://127.0.0.1");
  await page.addScriptTag({type:"module",content:bundle.outputFiles[0].text});
  await page.waitForFunction(()=>calls.some(([cmd])=>cmd==="ack"));
  assert.deepEqual(await page.evaluate(()=>calls.filter(([cmd])=>cmd==="show_approval_notification").map(c=>c[1])),
    ["A","B"],"a pending approval must not depend on selecting its chat");
  const en = createRequire(import.meta.url)("../src/locales/en-US.json").approval;
  const notifications = await page.evaluate(() => window.notifications);
  assert.deepEqual(notifications.map(({ title, body }) => [title, body]), [
    [en.notificationTitle, en.notificationBody.replace("{{summary}}", en.presentation.commandNotificationSummary)],
    [en.notificationTitle, en.notificationBody.replace("{{summary}}", en.presentation.genericNotificationSummary)],
  ]);
  assert.doesNotMatch(JSON.stringify(notifications), /PRIVATE-/, "the native payload must not include raw approval details");
  const queuedFrames = await page.evaluate(async () => {
    let frames = 0;
    const schedule = window.requestAnimationFrame;
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "hidden" });
    window.requestAnimationFrame = () => ++frames;
    try {
      for (let i = 0; i < 5; i++) await window.pollGoals();
      return frames;
    } finally {
      window.requestAnimationFrame = schedule;
      delete document.visibilityState;
    }
  });
  assert.equal(queuedFrames, 0, "background polls must not queue acknowledgements until the window can paint");
  for (const view of ["B","settings","A"]) {
    await page.evaluate(v=>select(v),view);
    await page.waitForFunction(v=>document.body.innerText===v+":2",view);
  }
  await page.evaluate(()=>update(null));
  await page.waitForFunction(()=>document.body.innerText==="A:unknown");
  await page.evaluate(()=>update(authority));
  await page.waitForFunction(()=>document.body.innerText==="A:2");
  const open = (kind,payload)=>page.evaluate(([kind,payload])=>listeners["vrcforge-"+kind+"-notification-action"]({payload}),[kind,payload]);
  await open("approval",{action:"dismiss",approvalId:"A"});
  await open("agent-question",{action:"dismiss",chatId:"B",questionId:"Q"});
  await page.evaluate(()=>window.dispatchEvent(new Event("blur")));
  const observed = await page.evaluate(()=>window.calls);
  assert.equal(observed.filter(([cmd])=>cmd==="listen").length,2);
  assert.deepEqual(observed.filter(([cmd])=>cmd==="show_approval_notification").map(c=>c[1]),["A","B"]);
  assert.equal(observed.filter(([cmd])=>cmd==="show_background_goal_notification").length,1);
  assert.deepEqual(observed.filter(([cmd])=>cmd==="ack"),[["ack",{chatId:"B",kind:"toast",deliveries:[{deliveryId:"goal",expectedRevision:3}]}]]);
  assert.deepEqual(observed.filter(([cmd])=>!["listen","show_approval_notification","show_background_goal_notification","ack"].includes(cmd)),[]);
  await open("agent-question",{action:"open",chatId:"B",questionId:"Q"});
  await open("approval",{action:"open",approvalId:"B"});
  await page.evaluate(()=>{window.authority=[];});
  await open("approval",{action:"open",approvalId:"A"});
  assert.deepEqual(await page.evaluate(()=>calls.slice(-6)),[
    ["upsert","pending"],["question","B","Q"],["snapshot",2],["approval","B"],["snapshot",0],["error",en.notificationExpired],
  ]);
  await page.evaluate(()=>dispose());
  assert.deepEqual(await page.evaluate(()=>Object.keys(listeners)),[]);
} finally {
  await browser.close();
}
