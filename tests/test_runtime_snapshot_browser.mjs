import assert from "node:assert/strict";
import { build } from "esbuild";
import { createRequire } from "node:module";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { createRoot } from "react-dom/client";
    import { flushSync } from "react-dom";
    import { useRuntimeWorkspace } from "./src/hooks/use-runtime-workspace";
    const root = createRoot(document.querySelector("main"));
    const noop = () => {};
    window.requests = [];
    window.fetch = url => new Promise(resolve => {
      window.requests.push({url: String(url), reply: data => resolve(Response.json(data))});
    });
    window.setInterval = callback => { window.poll = callback; return 1; };
    function View({ sessionId, connected }) {
      const state = useRuntimeWorkspace({endpoint:location.origin, runtimeConnected:connected, sessionId,
        activeRuntimeProjectPath:sessionId && "/" + sessionId, pendingApprovals:0, sending:false,
        applyConfirmedHealth:noop, setAgentApprovals:value => window.approvals=value, setError:noop});
      window.state = state;
      return <output>{state.runtimeRuns.map(run => run.turnId).join(",")}</output>;
    }
    window.select = (id, connected = true) => flushSync(() => root.render(<View sessionId={id} connected={connected}/>));
    window.select("A");
  ` }, define: { "process.env.NODE_ENV": '"test"' }, bundle: true, write: false, platform: "browser", format: "esm", jsx: "automatic",
});
const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(4000);
  page.on("pageerror", e => console.error(e));
  await page.route("http://snapshot.test/", route => route.fulfill({ contentType: "text/html", body: "<main></main>" }));
  await page.goto("http://snapshot.test/");
  await page.addScriptTag({ type: "module", content: bundle.outputFiles[0].text });
  const select = id => page.evaluate(id => window.select(id), id);
  const request = async i => {
    await page.waitForFunction(i => window.requests?.length > i, i);
    return new URL(await page.evaluate(i => window.requests[i].url, i));
  };
  const reply = (i, data) => page.evaluate(async ([i, data]) => {
    window.requests[i].reply(data);
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  }, [i, data]);
  const snapshot = (turnId, sessionId = "B", questions = []) => ({ok:true, runs:{runs:[{sessionId,clientTurnId:"retry",turnId,status:"running"}]},
    approvals:{approvals:[{id:turnId}]}, questions:{questions}, workspaceDiff:{ok:true}, activeDesktopActions:{actions:[{id:"stop",status:"running"}]}});
  assert.equal((await request(0)).searchParams.get("sessionId"), "A");
  await select("B");
  assert.equal((await request(1)).searchParams.get("projectRoot"), "/B");
  await reply(1, { ...snapshot("new"), goals: { goals: [{ goalId: "goal" }] },
    progress: { items: [{ id: "progress" }] }, memory: { memories: [{ id: "memory" }] },
    desktopActions: { actions: [{ id: "past" }] } });
  const scopedCounts = () => page.evaluate(() => {
    const { runtimeRuns, agentGoals, agentProgress, agentMemory, desktopActions } = window.state;
    return [runtimeRuns, agentGoals, agentProgress, agentMemory, desktopActions].map(rows => rows.length);
  });
  assert.deepEqual(await scopedCounts(), [1, 1, 1, 1, 1]);
  await reply(0, snapshot("old", "A"));
  assert.equal(await page.locator("output").textContent(), "new");
  await page.evaluate(() => window.state.patchRuntimeRun({sessionId:"B", clientTurnId:"retry", turnId:"old", status:"completed"}));
  assert.equal(await page.evaluate(() => window.state.runtimeRuns[0].status), "running");
  await select("");
  assert.deepEqual(await scopedCounts(), [0, 0, 0, 0, 0], "scope clears immediately, before the global action receipt");
  assert.equal((await request(2)).pathname, "/api/app/agent/desktop-actions");
  assert.equal((await request(2)).searchParams.get("activeOnly"), "true");
  assert.equal(await page.locator("output").textContent(), "");
  assert.equal(await page.evaluate(() => window.state.activeDesktopActions[0].id), "stop");
  await reply(2, {actions:[{id:"global", status:"running"}]});
  assert.deepEqual(await page.evaluate(() => [window.approvals[0].id, window.state.activeDesktopActions[0].id]), ["new","global"]);
  await select("B");
  await page.evaluate(() => { void window.state.refreshRuntimeRuns(); void window.state.refreshRuntimeRuns(); });
  assert.equal(await page.evaluate(() => window.requests.length), 4);
  await reply(3, snapshot("dirty"));
  assert.equal(await page.locator("output").textContent(), "");
  await request(4);
  await page.evaluate(() => window.state.toggleWorkspaceDiffReview());
  assert.equal((await request(5)).searchParams.get("includePatch"), "true");
  await reply(5, {ok:true, patch:"details"});
  await reply(4, snapshot("latest"));
  assert.equal(await page.locator("output").textContent(), "latest");
  assert.equal(await page.evaluate(() => window.state.workspaceDiff.patch), "details", "late summary must not erase open diff");
  await page.evaluate(() => window.poll());
  assert.equal((await request(6)).searchParams.get("includePatch"), "true", "poll uses current detail mode");
  await page.evaluate(() => window.state.toggleWorkspaceDiffReview());
  await page.evaluate(() => window.poll());
  assert.equal((await request(7)).searchParams.has("includePatch"), false);
  await reply(7, snapshot("summary"));
  await reply(6, snapshot("late-patch"));
  assert.equal(await page.locator("output").textContent(), "summary");
  await page.evaluate(() => window.state.toggleWorkspaceDiffReview());
  await request(8);
  await page.evaluate(() => window.state.toggleWorkspaceDiffReview());
  await reply(8, {ok:true, patch:"closed"});
  assert.equal(await page.evaluate(() => window.state.workspaceDiff.patch), undefined, "closed detail cannot replace summary");
  await select("");
  await reply(9, {actions:[{id:"global", status:"running"}]});
  await page.evaluate(() => { void window.state.cancelDesktopAction("global"); });
  assert.equal((await request(10)).pathname, "/api/app/agent/desktop-actions/global/cancel");
  await select("B");
  await reply(11, snapshot("after-stop"));
  await reply(10, {ok:true, action:{id:"global", status:"cancelled"}});
  assert.deepEqual(await page.evaluate(() => window.state.desktopActions), [], "late global stop must not create B history");
  await select("A");
  await select("B");
  await select("A");
  await reply(12, snapshot("stale-A", "A"));
  assert.equal((await request(14)).searchParams.get("sessionId"), "A");
  await reply(14, snapshot("fresh-A", "A"));
  await reply(13, snapshot("late-B"));
  assert.equal(await page.locator("output").textContent(), "fresh-A");
  const question = { questionId:"question-race", sessionId:"A", projectRoot:"/A", status:"pending", questionFeedbackRevision:0 };
  const visualQuestion = { ...question, questionId:"visual-race", kind:"visual_checkpoint" };
  const answer = { ...question, status:"answered", answer:"Confirmed", updatedAt:"2026-12-29T02:37:54+09:00" };
  const visualAnswer = { ...visualQuestion, status:"answered", answer:"Confirmed", updatedAt:"2026-12-29T02:37:54+09:00" };
  await page.evaluate(({question,visualQuestion,answer,visualAnswer}) => {
    window.state.upsertAgentQuestion(question);
    window.state.upsertAgentQuestion(answer);
    window.state.upsertAgentQuestion(question);
    window.state.upsertAgentQuestion(visualQuestion);
    window.state.upsertAgentQuestion(visualAnswer);
    window.state.upsertAgentQuestion(visualQuestion);
  }, {question,visualQuestion,answer,visualAnswer});
  await page.waitForFunction(() => window.state.agentQuestions.some(item => item.questionId === "question-race" && item.status === "answered"));
  assert.deepEqual(await page.evaluate(() => window.state.agentQuestions.map(item => [item.questionId,item.status])),
    [["visual-race","answered"],["question-race","answered"]], "same-revision realtime pending updates cannot replace answers");
  await page.evaluate(() => void window.state.refreshRuntimeRuns());
  await request(15);
  await reply(15, snapshot("late-question-snapshot", "A", [question,visualQuestion]));
  assert.deepEqual(await page.evaluate(() => window.state.agentQuestions.map(item => [item.questionId,item.status])),
    [["question-race","answered"],["visual-race","answered"]], "a late same-revision snapshot cannot restore either pending question");
  await page.evaluate(question => window.state.upsertAgentQuestion(question), { ...question, questionFeedbackRevision:1, status:"pending" });
  await page.waitForFunction(() => window.state.agentQuestions.some(item => item.questionId === "question-race" && item.status === "pending" && item.questionFeedbackRevision === 1));
  assert.equal(await page.evaluate(() => window.state.agentQuestions.find(item => item.questionId === "visual-race")?.status), "answered",
    "a new feedback revision reopens only its own question");
  await select("");
  assert.deepEqual(await page.evaluate(() => window.state.agentQuestions.map(item => [item.questionId, item.status])),
    [["question-race", "pending"]], "a connected project switch retains active questions but drops answered rows");
  await request(16);
  await reply(16, { actions: [{ id: "desktop", status: "running" }] });
  assert.deepEqual(await page.evaluate(() => window.state.activeDesktopActions.map(item => item.id)), ["desktop"]);
  await page.evaluate(() => { void window.state.refreshRuntimeRuns(); });
  assert.equal((await request(17)).pathname, "/api/app/agent/desktop-actions");
  assert.equal((await request(17)).searchParams.get("activeOnly"), "true");
  await page.evaluate(() => window.select("", false));
  assert.deepEqual(await page.evaluate(() => window.state.agentQuestions), [], "disconnect drops the old endpoint's questions");
  await reply(17, { actions: [{ id: "late", status: "running" }] });
  assert.deepEqual(await page.evaluate(() => window.state.activeDesktopActions), [], "disconnect clears stale stop targets");
  console.log("PASS scoped history, retry identity, global stop, merged refresh and diff ordering");
} finally {
  await browser.close();
}
