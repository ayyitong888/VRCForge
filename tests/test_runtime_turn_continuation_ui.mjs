import assert from "node:assert/strict";
import { deliveryPage, loadChatModules } from "./fixtures/chat-delivery.mjs";

const { runtimeContinuationDeliveryState } = await loadChatModules(
  'export { runtimeContinuationDeliveryState } from "./src/hooks/use-runtime-turn-continuation";',
);
const event = { sessionId: "session", clientTurnId: " client ", turnId: "backend-turn", continuationSource: "foreground_completed" };
const stored = (response) => [{ type: "agent", response }];
assert.equal(runtimeContinuationDeliveryState(event, stored({ sessionId: "session", clientTurnId: "client" })), "stored");
assert.equal(runtimeContinuationDeliveryState(event, stored({ session_id: "session", turn_id: "backend-turn" })), "stored");
assert.equal(runtimeContinuationDeliveryState(event, stored({ sessionId: "previous", clientTurnId: "client", turnId: "backend-turn" })), "append");
assert.equal(runtimeContinuationDeliveryState(event, stored({ sessionId: "session", clientTurnId: "different", turnId: "backend-turn" })), "append");
const retriedTurn = { type: "agent", completedAt: "2026-12-07T10:03:00Z",
  response: { sessionId: "session", clientTurnId: "client", turnId: "retry-turn", status: "failed" } };
assert.equal(runtimeContinuationDeliveryState({ ...event, completedAt: "2026-12-07T10:02:00Z" }, [retriedTurn]), "stale");
assert.equal(runtimeContinuationDeliveryState({ ...event, completedAt: "2026-12-07T10:04:00Z" }, [retriedTurn]), "replace-failed");
const parked = { sessionId: "session", clientTurnId: "client", turnId: "backend-turn", status: "parked",
  continuationSource: "question_answered", plan: { nextStep: "waiting_for_tool" } };
const stopped = { ...parked, continuationSource: "foreground_interrupted", status: "interrupted",
  dispatchStopped: true, plan: { nextStep: "interrupted" } };
assert.equal(runtimeContinuationDeliveryState(stopped, stored(parked)), "replace-stopped");
assert.equal(runtimeContinuationDeliveryState(stopped, stored(stopped)), "stored");
assert.equal(runtimeContinuationDeliveryState(parked, stored(stopped)), "stale");
assert.equal(runtimeContinuationDeliveryState(event, stored(stopped)), "stale");
assert.equal(runtimeContinuationDeliveryState(stopped, [retriedTurn]), "stale", "an older stop cannot replace a retry");
const child = { ...event, clientTurnId: "child", turnId: "child-turn", continuationSource: "sub_agent_finished",
  parentClientTurnId: "client", parentTurnId: "backend-turn" };
assert.equal(runtimeContinuationDeliveryState(child, stored(stopped)), "stale");
assert.equal(runtimeContinuationDeliveryState({ ...child, parentTurnId: "retry-turn" }, stored(stopped)), "append");

await deliveryPage(`
  import { useRuntimeTurnContinuationDelivery } from "./src/hooks/use-runtime-turn-continuation";
  import { fetchRuntimeContinuations } from "./src/lib/api/app";
  const chats = [{id:"visible", sessionId:"other", items:[]}, {id:"owner", sessionId:"session", items:[]}];
  const received = [];
  function Harness() {
    window.deliver = useRuntimeTurnContinuationDelivery({
      endpoint: location.origin, chats, appendToChat: (chatId, item) => received.push({chatId, item}),
    });
    return null;
  }
  render(<Harness/>);
  window.recover = async () => {
    const records = await fetchRuntimeContinuations(location.origin, new AbortController().signal);
    return { accepted: records.map(record => window.deliver(record)), received };
  };
`, async page => {
  const receipt = { ...event, schema: "vrcforge.runtime_turn_event.v1", status: "completed", plan: { nextStep: "done" } };
  const completedAt = "2026-12-07T10:04:00Z";
  const records = [receipt, receipt, { ...receipt, clientTurnId: "", turnId: "server-id",
    continuationSource: "sub_agent_finished", completedAt },
    { ...receipt, sessionId: "unknown" }, { ...receipt, continuationSource: "other" }];
  await page.route("**/api/app/runtime/continuations", route => route.fulfill({ json: records }));
  const { accepted, received } = await page.evaluate(() => window.recover());
  assert.deepEqual(accepted, [true, true, true, false, false]);
  assert.deepEqual(received.map(({chatId, item}) => [chatId, item.id, item.completedAt]), [
    ["owner", "runtime-reply-client", undefined], ["owner", "runtime-reply-server-id", completedAt],
  ]);
  assert.equal((await page.evaluate(() => window.recover())).received.length, 2);
});

// The foreground row is withdrawn before a refreshed ledger or a queued desktop event arrives.
await deliveryPage(`
  import { mockIPC } from "@tauri-apps/api/mocks";
  import { emit } from "@tauri-apps/api/event";
  import { initializeI18n } from "./src/i18n";
  import { useDesktopEvents } from "./src/app/desktop-events";
  import { useChatRunController } from "./src/features/chat/turns/use-chat-run-controller";
  import { useWithdrawnInputs } from "./src/features/chat/turns/use-withdrawn-inputs";
  import { useRuntimeTurnActivity } from "./src/hooks/use-runtime-turn-activity";
  import { materializeLiveTurns } from "./src/lib/live-chat-turn";
  import { ConversationCard } from "./src/components/chat/conversation-card";
  await initializeI18n();
  const identity = { sessionId:"session", clientTurnId:"input", turnId:"original" };
  const cancelled = { ...identity, status:"cancelled", plan:{nextStep:"cancelled",reply:"",summary:""} };
  mockIPC((command, {request}) => {
    if (command === "send_agent_message") return new Promise(resolve => { window.finish = () => resolve(cancelled); });
    if (command === "request_agent_run_cancel") {
      window.cancel = request;
      return window.ack;
    }
    if (command === "list_agent_run_followups") return { ok:true, items:[] };
    if (command === "fetch_agent_run_timeline") return {
      ok:true, run:window.run, events:[], nextSequence:0, hasMore:false,
    };
    if (command === "fetch_agent_turn_response") return { ...identity, ok:true, status:"completed", response:cancelled };
    throw Error(command);
  }, {shouldMockEvents:true});
  function Harness() {
    const [chats,setChats] = React.useState([{id:"owner",sessionId:"session",title:"Saved",items:[]}]);
    const [runs,setRuns] = React.useState([]);
    const [connected,setConnected] = React.useState(true);
    window.setConnected = setConnected;
    window.connected = connected;
    const current = React.useRef(chats[0]);
    const updateChat = React.useCallback((id,change) => {
      const next = change(materializeLiveTurns(current.current));
      if (next === current.current) return false;
      current.current = next;
      setChats([next]);
      return true;
    }, []);
    const common = {chats,updateChat,getChatById:()=>current.current,endpoint:location.origin,runtimeConnected:true};
    const controller = window.controller = useChatRunController({...common,ensureActiveChat:()=>"owner",
      appendToChat:(id,item)=>updateChat(id,c=>({...c,items:[...c.items,item]})),touchChat:c=>c,
      persistChatsNow:async()=>{},refresh:async()=>{},refreshRuntimeRuns:async()=>{},
      setError:e=>{window.error=e;},reportChatSaveError:e=>{throw e;},traceSteerDelivery:()=>{}});
    useWithdrawnInputs(chats,location.origin,()=>{},updateChat,e=>{throw e;});
    const external = useRuntimeTurnActivity({...common,runs,runtimeConnected:connected,historyOwnsBackfill:true,
      deliver:event=>{window.received=event;return true;}});
    useDesktopEvents(location.origin,{applyRuntimeDelta:controller.applyRuntimeDelta,
      applyQuestionRuntimeDelta:()=>{},applyExternalRuntimeDelta:external});
    window.snapshot = (status,turnId=identity.turnId) => { window.run = {...identity,status,turnId}; setRuns([window.run]); };
    window.items = () => materializeLiveTurns(current.current).items;
    return <>{chats[0].items.filter(i=>i.type==="streaming").map(item=><ConversationCard key={item.id} item={item}/>)}</>;
  }
  render(<Harness/>);
  window.delta = (textDelta,turnId=identity.turnId) => emit("vrcforge-backend-event",
    {type:"agentRuntimeDelta",...identity,turnId,textDelta,phase:"receiving_response"});
`, async page => {
  for (const native of [false,true]) {
    if (native) { await page.reload(); await page.waitForFunction(() => window.ready); }
    await page.evaluate(native => {
      window.ack = native ? {ok:true,status:"cancel_requested"} : {ok:true,dispatchStopped:true};
      window.send = window.controller.submitTurn({id:"input",chatId:"owner",sessionId:"session",text:"Check",attachments:[]});
    }, native);
    await page.waitForFunction(() => window.finish !== undefined);
    await page.evaluate(() => window.delta("Before stop"));
    await page.locator("[data-chat-live-reply]").filter({hasText:"Before stop"}).waitFor();
    await page.evaluate(() => window.controller.stopCurrentRun("owner"));
    await page.waitForFunction(() => window.cancel);
    assert.equal(await page.evaluate(() => window.cancel.turnId), "original");
    if (native) {
      assert.equal(await page.evaluate(() => window.controller.sending), true, "acceptance alone keeps the reader");
      await page.evaluate(() => window.finish());
    }
    await page.waitForFunction(() => !window.controller.sending && !window.items().length);
    await page.evaluate(() => window.delta("Late text"));
    assert.deepEqual(await page.evaluate(() => window.items()), [], "a withdrawn turn stays withdrawn without a snapshot");
    await page.evaluate(() => window.setConnected(false));
    await page.waitForFunction(() => !window.connected);
    await page.evaluate(() => window.setConnected(true));
    await page.waitForFunction(() => window.connected);
    await page.evaluate(() => window.snapshot("running"));
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    assert.deepEqual(await page.evaluate(() => window.items()), [], "a stale run cannot reopen the old stream");
    if (!native) {
      await page.evaluate(() => window.snapshot("cancelled"));
      await page.waitForFunction(() => window.received?.status === "cancelled");
      assert.equal(await page.evaluate(() => window.received.turnId), "original");
    }
    await page.evaluate(() => window.snapshot("running","retry"));
    await page.waitForFunction(() => window.items().some(item => item.turnId === "retry"));
    await page.evaluate(() => window.delta("New text","retry"));
    await page.locator("[data-chat-live-reply]").filter({hasText:"New text"}).waitFor();
    assert.equal(await page.locator("[data-chat-live-reply]").count(), 1);
  }
});
console.log("runtime turn continuation UI contract passed");
