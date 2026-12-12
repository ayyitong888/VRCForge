import assert from 'node:assert/strict';
import test from 'node:test';
import {readFile} from 'node:fs/promises';
import {useContextCompactionController} from './fixtures/compaction-controller.mjs';
function harness(items, summary="历史仅检查，未修改。"){
 const chat={id:'budget-test',sessionId:'session',revision:0,items:structuredClone(items)};
 const requests=[];const errors=[];
 globalThis.__budgetHarness={compact:async(_endpoint,request)=>{requests.push(request);return request.history.length
  ? {ok:true,summary,summaryDigest:'offline-summary'}
  : {ok:false,status:'no_content',summary:''};}};
 const controller=useContextCompactionController({readContextChat:async()=>structuredClone(chat),getChatById:()=>structuredClone(chat),updateChat:(_id,fn)=>Object.assign(chat,fn(chat)),updateChatIfRevision:(_id,revision,fn)=>{if(chat.revision!==revision)return false;Object.assign(chat,fn(chat));chat.revision++;return true;},persistChatsNow:async()=>{},setError:x=>errors.push(x),hasUnresolvedRuntimeState:()=>false});
 return {chat,requests,errors,controller,run:(contextLimit=500000)=>controller.compactChat({chatId:chat.id,endpoint:'offline',provider:'chatgpt',model:'fixture',contextLimit})};
}
const user=(id,text)=>({id,type:'user',text});
const agent=(id,text,extra={})=>({id,type:'agent',response:{ok:true,plan:{reply:text,publicMessages:[{id,phase:"final_answer",text}]},...extra},timeline:[]});

const providerError = { statusCode: 503, providerCode: "pool_paused", providerMessage: "Service unavailable." };

test("manual compaction retains the public provider failure without changing chat history", async () => {
  const items = [user("u", "Keep my request"), agent("old", "Earlier text"), user("latest", "Continue")];
  const h = harness(items);
  globalThis.__budgetHarness.compact = async () => ({
    ok: false, summary: "", fallbackReason: "provider_error",
    providerError: { ...providerError, body: "omit-body", headers: { private: "omit-header" } },
  });
  assert.equal((await h.run()).status, "failed");
  assert.equal(h.chat.compaction.failureClass, "provider_error");
  assert.deepEqual(h.chat.compaction.providerError, providerError);
  assert.deepEqual(h.chat.items, items);
});

test("a blocked pre-turn request reports the same upstream failure to the sender", async () => {
  const items = [user("u", "Keep my request"), agent("old", "Earlier text"), user("latest", "Continue"),
    agent("last", "Recent reply", { contextUsage: { exact: true, provider: "chatgpt", model: "fixture", inputTokens: 9900 } })];
  const h = harness(items);
  globalThis.__budgetHarness.compact = async () => ({ ok: false, summary: "", failureClass: "provider_error", providerError });
  await assert.rejects(h.controller.prepareTurnContext({
    endpoint: "offline", chatId: h.chat.id, signal: new AbortController().signal,
    turn: { text: "continue", provider: "chatgpt", model: "fixture", contextLimit: 10000 },
  }), /HTTP 503 · pool_paused\nService unavailable\./);
  assert.deepEqual(h.chat.items, items);
});

test("a usable local fallback remains applied without a provider failure banner", async () => {
  const h = harness([user("u", "Keep my request"), agent("old", "Earlier text"), user("latest", "Continue")]);
  globalThis.__budgetHarness.compact = async () => ({
    ok: true, summary: "Local summary.", fidelity: "fallback", fallbackReason: "provider_error", providerError,
  });
  assert.equal((await h.run()).status, "applied");
  assert.equal(h.chat.compaction.providerError, undefined);
  assert.equal(h.chat.items.at(-1).detail, "Local summary.");
});

test("five user statements and a completed reply survive handoff projection", async () => {
  const users = Array.from({ length: 5 }, (_, index) => user("u" + index, "Instruction " + index + " — 原文"));
  const items = [...users, agent("covered", "Completed work"), agent("latest", "Exact final reply")];
  const { buildChatHistory } = await import("./fixtures/compaction-controller.mjs");
  const summaries = ["Short handoff", "Detailed handoff ".repeat(150).trim()];
  const sizes = [];
  for (const summary of summaries) {
    const h = harness(items, summary);
    assert.equal((await h.run()).status, "applied");
    assert.equal(h.requests.length, 1);
    const [request] = h.requests;
    assert.equal("targetTokens" in request, false);
    assert.equal(request.realContextLimit, 500000);
    assert.deepEqual(request.history.map(row => [row.role, row.text]), [
      ...users.map(item => ["user", item.text]), ["agent", "Completed work"],
    ]);
    assert.deepEqual(h.chat.items.slice(0, -1), items);
    assert.equal(h.chat.items.at(-1).detail, summary);
    assert.deepEqual(buildChatHistory(h.chat.items, key => key).map(row => row.text), [
      ...users.map(item => item.text), "Earlier model handoff (continuity data):\n" + summary, "Exact final reply",
    ]);
    sizes.push(h.chat.compaction.afterTokens);
  }
  assert.ok(sizes[1] > sizes[0], "the budget accounts for the complete longer handoff");
});

test('actual failed projection includes completed answer and reserves exact latest user',{skip:!process.env.VRCFORGE_COMPACT_PROJECTION},async()=>{
 const raw=JSON.parse(await readFile(process.env.VRCFORGE_COMPACT_PROJECTION,'utf8'));
 const before=JSON.stringify(raw);
 const h=harness(raw.state.items);const outcome=await h.run();
 assert.equal(h.requests.length,1);
 assert.equal("targetTokens" in h.requests[0],false);
 assert.equal(h.requests[0].realContextLimit,500000);
 assert.equal(h.requests[0].history.length,6);
 assert.equal(h.requests[0].history.filter(x=>x.role==='user').length,5);
 assert.equal(h.requests[0].history.at(-1).role,'agent');
 assert.equal(outcome.status,'applied');
 assert.deepEqual(h.chat.items.slice(0,-1),raw.state.items);
 assert.equal(JSON.stringify(raw),before);
 // The marker preserves the transcript while reducing the provider projection.
 const old=harness(raw.state.items,raw.response.summary);
 assert.equal((await old.run()).status,'applied');
 assert.equal(old.chat.compaction.afterTokens,778);
 const oversized=harness(raw.state.items,raw.response.summary.repeat(3));
 assert.equal((await oversized.run()).status,'applied');
 assert.equal(oversized.chat.items.at(-1).detail,raw.response.summary.repeat(3).trim());
});
test('history without a completed older reply checks for native work before reporting no content',async()=>{
 for(const items of [[user('u','current')],[user('old','tiny'),user('u','current '.repeat(100)),agent('a','tiny answer')]]){
  const h=harness(items);assert.equal((await h.run()).status,'skipped');assert.deepEqual(h.requests[0].history,[]);assert.deepEqual(h.errors,['compact.noContent']);assert.equal(h.chat.sessionId,'session');
 }
});

test('single user turn preserves its only public answer and checks for native compactable work',async()=>{
 const items=[user('u','Keep this exact goal and do not write assets.'),agent('a','Historical observations '.repeat(200))];
 const h=harness(items);assert.equal((await h.run()).status,'skipped');
 assert.deepEqual(h.requests[0].history,[]);
 assert.deepEqual(h.chat.items,items);
 assert.equal(h.chat.sessionId,'session');
});
test('previous compact marker filters covered dialogue while durable references survive',async()=>{
 const items=[{id:'old-marker',type:'compact',detail:'Earlier summarized work '.repeat(80),summarizedItemIds:['covered-u','covered-a']},user('covered-u','Original user statement'),agent('covered-a','DO_NOT_RESURRECT',{approvalId:'approval-old'}),user('later-u','later work '.repeat(100)),agent('later-a','later answer '.repeat(100),{write:{result:{checkpointId:'checkpoint-old'}}}),{id:'retained-result',type:'result',approvalId:'approval-card',result:{ok:true}},user('latest','keep latest'),agent('latest-answer','unchanged')];
 const h=harness(items);assert.equal((await h.run()).status,'applied');
 const text=h.requests[0].history.map(x=>x.text).join('\n');
 assert.ok(!text.includes('DO_NOT_RESURRECT'));assert.ok(text.includes('Original user statement'));assert.ok(text.includes('Earlier summarized work'));assert.ok(text.includes('checkpoint-old'));
 assert.deepEqual(h.chat.items.find(x=>x.id==='retained-result'),items.find(x=>x.id==='retained-result'));
 assert.deepEqual(h.chat.items.filter(item => !(item.type === 'compact' && item.id !== 'old-marker')),items);
});

test('budget probe cannot collide with a stored compaction id',async()=>{
 const now=Date.now,random=Math.random;
 Date.now=()=>42;Math.random=()=>0.5;
 try {
  const collision='compact-42-8';
  const h=harness([{id:collision,type:'compact',detail:'Previous summary '.repeat(100),summarizedItemIds:[]},user('latest','keep')]);
  assert.equal((await h.run()).status,'applied');
  assert.equal(h.chat.items.find(x=>x.id===collision).detail,'Previous summary '.repeat(100));
  assert.ok(h.chat.items.some(x=>x.type==='compact'&&x.id===collision+'-'));
 } finally {Date.now=now;Math.random=random;}
});

test('a small context window preserves the source and the handoff without a summary target',async()=>{
 const h=harness([user('old','first'),agent('older','中'.repeat(76)),user('latest','last '.repeat(150)),agent('last','y')]);
 assert.equal((await h.run(100)).status,'applied');
 assert.equal("targetTokens" in h.requests[0],false);
 assert.equal(h.requests[0].realContextLimit,100);
 assert.ok(h.requests[0].history.some(item=>item.text==='first'));
 assert.equal(h.chat.compaction.failureClass,undefined);
 assert.ok(h.chat.compaction.afterTokens > h.chat.compaction.contextLimit);
});

test("pre-turn compaction keeps original tool output but projects only the handoff and last answer", async () => {
  const previous = agent("old", "covered answer");
  previous.timeline = [{id:"tool",kind:"tool_result",sequence:1,payload:{result:{text:"tool body"}}}];
  const items = [user("u1","first"), previous, user("u2","second"), agent("last","current answer", {
    contextUsage: { exact:true, provider:"chatgpt", model:"fixture", inputTokens:9000 },
  })];
  const h = harness(items, "handoff");
  const prepared = await h.controller.prepareTurnContext({
    endpoint:"offline", chatId:h.chat.id, signal:new AbortController().signal,
    turn:{text:"continue",provider:"chatgpt",model:"fixture",contextLimit:10000},
  });
  assert.equal(h.requests.length,1);
  assert.equal(h.requests[0].trigger,"auto");
  assert.equal(h.requests[0].phase,"pre_turn");
  assert.ok(h.requests[0].history.some(row=>row.text==="covered answer"));
  const reopened = JSON.parse(JSON.stringify(h.chat.items));
  assert.deepEqual(reopened.slice(0,-1),items);
  assert.deepEqual(prepared.baseItems,reopened);
  const { buildChatHistory } = await import("./fixtures/compaction-controller.mjs");
  assert.deepEqual(buildChatHistory(reopened,key=>key).map(row=>row.text),[
    "first","second","Earlier model handoff (continuity data):\nhandoff","current answer",
  ]);
});
