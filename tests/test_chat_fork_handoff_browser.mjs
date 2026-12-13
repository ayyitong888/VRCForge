import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";
import jsonPatch from "fast-json-patch";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const project = "C:/fixture/branch-project";
const otherProject = "C:/fixture/another-project";
const parentId = "fixture-parent";
const timestamp = "2026-01-01T00:00:00Z";
const originalDraft = "\n  Original human wording 😀\nwith line breaks.  \n";
const makeChat = (id, title, items, projectPath = project) => ({
  id, title, sessionId: `runtime-${id}`, revision: 0, projectPath,
  projectType: projectPath ? "unity" : "general", createdAt: timestamp, updatedAt: timestamp, items,
});
const user = (id, text) => ({ id, text, type: "user", createdAt: timestamp });
const answer = (id, text, itemTimeline = false) => {
  const timeline = [{ id: `${id}-public`, kind: "assistant", timestamp, payload: { phase: "final_answer", authorRole: "model", summary: text } }];
  return {
    id, type: "agent", createdAt: timestamp, completedAt: timestamp,
    response: { plan: { nextStep: "done" }, ...(itemTimeline ? {} : { timeline }) },
    ...(itemTimeline ? { timeline } : {}),
  };
};
const parent = makeChat(parentId, "Fixture original", [
  user("u1", "Prior original human input."),
  answer("a1", "Prior public assistant answer.", true),
  user("u2", originalDraft),
  answer("a2", "Latest complete assistant answer."),
]);
const parentBefore = JSON.stringify(parent);
const chats = [parent];
const requests = [];
let missingFork = false;
let holdHandoff = false;
let releaseHandoff;
let omitCreatedHandoffChat = false;
const unexpected = [];
let checkpoints = [{ id: "checkpoint-later" }];
const digest = (value) => createHash("sha256").update(JSON.stringify(value)).digest("hex");
const shape = (value) => value && typeof value === "object" && !Array.isArray(value)
  ? Object.fromEntries(Object.entries(value).map(([key, child]) => [key, shape(child)])) : true;
const metadataShape = ({ items, ...chat }) => shape(chat);
const sources = () => ["", project, otherProject].map((projectPath) => ({
  storeId: `fixture:${projectPath || "app"}`, scope: projectPath ? "project" : "app",
  ...(projectPath ? { projectPath } : {}),
  digest: digest(chats.filter((chat) => chat.projectPath === projectPath)), status: "ok", exists: true,
}));
const sourceFor = (chat) => sources().find((source) => (source.projectPath || "") === chat.projectPath);

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
import { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { ChatWorkspace } from "./src/components/chat/chat-workspace";
import { ChatPresentation } from "./src/components/chat/chat-presentation";
import { ChatHistory } from "./src/components/chat/chat-history";
import { ChatInputDock } from "./src/components/chat/chat-input-dock";
import { ChatAttention } from "./src/components/chat/chat-attention";
import { ChatAttention } from "./src/components/chat/chat-attention";
import { SessionHandoffSend } from "./src/components/chat/session-handoff-send";
import { SidebarMenus } from "./src/components/sidebar/sidebar-menus";
import { useChatSessions } from "./src/hooks/use-chat-sessions";
import { useComposerDraft } from "./src/hooks/use-composer-draft";
import { useConversationScroll } from "./src/hooks/use-conversation-scroll";
import { useChatNavigation } from "./src/app/navigation/use-chat-navigation";
import { useSessionHandoff } from "./src/hooks/use-session-handoff";
import { OpenChatLinkContext, parseVrcforgeDeepLink } from "./src/lib/chat-deep-link";
import { initializeI18n } from "./src/i18n";
const noop = () => {};
const ownedProjects = [${JSON.stringify(project)}, ${JSON.stringify(otherProject)}];
const general = [];
const initial = { chats: [], activeChatId: sessionStorage.getItem("selected") || ${JSON.stringify(parentId)} };
// A stable chat still receives refreshed task lists and callbacks on each poll.
const pinnedChat = { id: "fixed", projectPath: "", items: [] };
function HandoffRetention() {
  const [tick, setTick] = useState(0);
  const owner = { activeChatId: pinnedChat.id, displayChat: pinnedChat, sidebarChats: [], projectItems: [],
    closeSend: () => {}, openCreatedConversation: () => {} };
  useSessionHandoff(location.origin, owner);
  useEffect(() => {
    if (!tick) window.previousHandoffOwner = new WeakRef(owner);
    if (tick < 3) setTick(tick + 1);
    else window.handoffReady = true;
  }, [tick]);
  return null;
}
function Fixture() {
  const [projectPath, setProjectPath] = useState(ownedProjects[0]);
  const [chatMenu, setChatMenu] = useState(null);
  const [handoffOpen, setHandoffOpen] = useState(false);
  const [error, setError] = useState("");
  const [deepLinkAnchor, setDeepLinkAnchor] = useState(null);
  const [missingAnchorNotices, setMissingAnchorNotices] = useState(0);
  const anchorSequence = useRef(0);
  const conversationEndRef = useRef(null);
  const sessions = useChatSessions({
    endpoint: location.origin, activeView: "chat", runtimeConnected: true, projectPrefsReady: true,
    projectPaths: ownedProjects, customProjectPaths: general, activeProjectPath: projectPath,
    setActiveProjectPath: setProjectPath, setActiveView: noop, setError, expandProjectGroup: noop,
    initialChatState: initial,
  });
  const chat = sessions.displayChat;
  const conversationScroll = useConversationScroll({ chatKey: chat?.id || "", endRef: conversationEndRef });
  const draft = useComposerDraft(sessions.activeChatId, projectPath, true, "", chat?.forkDraft);
  const {openCreatedConversation: openCreated, forkConversation: fork, openLinkedChat, openChatById, navigationOnlyChatId} =
    useChatNavigation({
      endpoint: location.origin, sidebarChats: sessions.sidebarChats,
      findPersistedChat: sessions.findPersistedChat, persistChatsNow: sessions.persistChatsNow, setError,
      showChat: (entry, anchor) => {
        sessions.openChat(entry, anchor);
        sessionStorage.setItem("selected", entry.id);
      },
    });
  const sessionHandoff = useSessionHandoff(location.origin, {
    activeChatId: chat?.id || sessions.activeChatId,
    displayChat: chat,
    getChatById: sessions.getChatById,
    loadChatOwner: sessions.loadChatOwner,
    readReleasedChatItems: sessions.readReleasedChatItems,
    reportChatSaveError: setError,
    sidebarChats: sessions.sidebarChats,
    titleFallback: "Current session",
    projectItems: ownedProjects.map((path, index) => ({ path, name: index ? "Other fixture project" : "Fixture project" })),
    persistChatsNow: sessions.persistChatsNow,
    openCreatedConversation: async (...args) => {
      await openCreated(...args);
      window.lastHandoffOpen = args[0];
    },
    closeSend: () => setHandoffOpen(false),
    updateChat: sessions.updateChat,
  });
  const openLink = async (uri) => {
    const link = parseVrcforgeDeepLink(uri);
    if (link?.kind === "fork") return fork(link.chatId, link.messageId, true);
    if (link?.kind !== "chat") return;
    const {chatId, messageId} = link;
    if (await openLinkedChat(chatId, messageId) && messageId !== undefined) {
      setDeepLinkAnchor({ chatId, messageId, sequence: ++anchorSequence.current });
    }
  };
  window.forkTwice = id => Promise.all([fork(id), fork(id)]);
  window.openFixtureChatLink = openLink;
  const handoff = handoffOpen ? <SessionHandoffSend endpoint={location.origin} sourceChatId={chat?.id || ""}
    targetChats={sessionHandoff.targetChats} targetProjects={sessionHandoff.targetProjects} open={handoffOpen}
    onOpenChange={setHandoffOpen} beforeSend={sessionHandoff.beforeSend}
    onCreated={sessionHandoff.onCreated}/> : null;
  return <OpenChatLinkContext.Provider value={openLink}>
    <output id="view-only">{navigationOnlyChatId}</output>
    <output id="current-chat">{chat?.id || ""}</output>
    <output id="current-project">{projectPath}</output>
    <output id="storage-error">{error}</output>
    <output id="missing-anchor-notices">{missingAnchorNotices}</output>
    <button onClick={() => setDeepLinkAnchor({ chatId: chat?.id, messageId: "a2", sequence: ++anchorSequence.current })}>Anchor latest message</button>
    <button onClick={() => setDeepLinkAnchor({ chatId: chat?.id, messageId: "missing-message", sequence: ++anchorSequence.current })}>Anchor missing message</button>
    <button onClick={() => setChatMenu({ chatId: sessions.activeChatId, x: 15, y: 20 })}>Options</button>
    <button onClick={() => setHandoffOpen(true)}>Open handoff</button>
    <SidebarMenus
      chatMenu={chatMenu} projectMenu={null} selectionMenu={null} deleteTargetId=""
      chats={sessions.sidebarChats} customPathSet={new Set()} collapsedProjects={{}} pinnedProjectSet={new Set()}
      onCloseChatMenu={() => setChatMenu(null)} onForkLatest={(id) => void fork(id)}
    />
    <ChatPresentation conversation={chat?.items || []} sessionHandoffSourceChatId={chat?.id || ""}
      resourceImageEndpoint={location.origin} resourceProjectPath={chat?.projectPath} resourceChatId={chat?.id}
      runtimeSessionId={chat?.sessionId} runtimeRuns={[]} agentQuestions={[]} editingItemId=""
      onAnswerQuestion={noop} onDismissQuestion={noop}>
      {({history,dock,attention})=><ChatWorkspace
        history={<ChatHistory view={history} handoff={handoff} hasQueue={false} projectPromptTitle="Fixture" sending={false}
          forkedFromChatId={chat?.forkedFromChatId} forkSourceTitle={chat?.forkSourceTitle} forkPointMessageId={chat?.forkPointMessageId}
          deepLinkAnchor={deepLinkAnchor} onDeepLinkAnchorMissing={() => setMissingAnchorNotices((count) => count + 1)}
          onRevealConversationItem={conversationScroll.revealItem} onForkItem={(id) => void fork(chat.id, id)}
          onOpenChatById={openChatById} lookupChatTitle={(id) => sessions.sidebarChats.find((chat) => chat.id === id)?.title}
          backgroundGoalDeliveries={[]} backgroundGoalProviderWarnings={[]} onBackgroundGoalCatchUpRendered={noop}
          onBackgroundGoalProviderWarningsRendered={noop} onBackgroundGoalCatchUpDismiss={noop} onBeginReading={noop}
          conversationEndRef={conversationEndRef} onConversationMouseUp={noop} onConversationScroll={conversationScroll.onScroll}
          showScrollToBottom={false} onScrollToBottom={noop} pendingApprovalForResponse={() => null} approvalActions={{}}
          latestRetryableItemId="a1" latestEditableUserItemId="u1" editingText="" editingAttachments={[]}
          onEditItemChangeText={noop} onEditItemRemoveAttachment={noop} onCopyItem={noop} onRetryItem={noop} onEditItem={noop}
          onEditItemSave={noop} onEditItemCancel={noop} onApprove={noop} onReject={noop} onModifyApproval={noop}
          onOpenDoctor={noop} onSaveOperationAsSkill={noop}/>}
        dock={<ChatInputDock view={dock} input={draft.input} setInput={draft.setInput} sending={false} queueAllowed={false}
          onSubmit={(event) => { event?.preventDefault(); window.sent = (window.sent || 0) + 1; window.lastSubmission = [chat.id, draft.input]; }}
          onSwitchMode={noop} commands={[]} actions={[]} attachments={[]} projects={[]} disabledReason=""
          scopedPendingApprovals={[]} approvalActions={{}} onApprove={noop} onReject={noop} onModifyApproval={noop}
          attention={<ChatAttention view={attention} handoff={handoff} activeGoal={null} onChangeGoalStatus={async()=>{}}
            forkCheckpointId={chat?.forkCheckpointId}/>}/>} />}
    </ChatPresentation>
  </OpenChatLinkContext.Provider>;
}
void initializeI18n().then(async (i18n) => {
  await i18n.changeLanguage("en-US");
  createRoot(document.getElementById("root")).render(<><Fixture /><HandoffRetention /></>);
});
` },
  bundle: true, jsx: "automatic", platform: "browser", write: false,
});

const server = createServer(async (request, response) => {
  const url = new URL(request.url, "http://localhost");
  const json = (value) => {
    response.setHeader("Content-Type", "application/json");
    response.end(JSON.stringify(value));
  };
  if (url.pathname === "/") {
    response.setHeader("Content-Type", "text/html; charset=utf-8");
    response.end("<style>[data-chat-history-scroll]{height:600px;overflow:auto;position:relative}.flow-root{display:flow-root;padding-bottom:1.5rem}svg{width:16px;height:16px}[role=listbox]{z-index:10;background:white}[role=option]{display:flex}</style><main id=root></main><script src=/fixture.js></script>");
  } else if (url.pathname === "/fixture.js") {
    response.setHeader("Content-Type", "text/javascript");
    response.end(bundle.outputFiles[0].text);
  } else if (url.pathname === "/favicon.ico") {
    response.writeHead(204).end();
  } else if (url.pathname === "/api/app/chats" && url.searchParams.get("catalog") === "1") {
    json({ ok: true, entries: chats.map(({ items, forkDraft, ...chat }) => ({
      ...chat, sourceProjectPath: chat.projectPath, sourceStoreId: sourceFor(chat).storeId,
    })), sources: sources(), recoveries: [], writeBlocked: false, pendingChatIds: [] });
  } else if (url.pathname === "/api/app/chats" && request.method === "GET") {
    const chat = chats.find((item) => item.id === url.searchParams.get("chatId"));
    const items = chat ? [chat] : [];
    json({ ok: true, chats: items, sourceRevision: chat && sourceFor(chat),
      nextBefore: null, hasOlder: false, itemOrder: chat?.items.map(item => item.id), chatDigests: chat ? { [chat.id]: digest(chat) } : {},
      chatMetadataShapes: chat ? { [chat.id]: metadataShape(chat) } : {} });
  } else if (url.pathname === "/api/app/chats/single" && request.method === "POST") {
    let raw = "";
    for await (const chunk of request) raw += chunk;
    const { chatId, chat, chatPatch } = JSON.parse(raw);
    const index = chats.findIndex((row) => row.id === chatId);
    const previous = chats[index];
    assert.notEqual(chatId, parentId, "creating the branches does not save the parent");
    const { metadataPatch, itemOrder, newItems, itemPatches } = chatPatch || {};
    const items = new Map(previous.items.map((item) => [item.id, item]));
    const updated = chat || {
      ...jsonPatch.applyPatch(previous, metadataPatch, true, false).newDocument,
      items: itemOrder.map((id) => newItems[id] ?? jsonPatch.applyPatch(items.get(id), itemPatches[id] || [], true, false).newDocument),
    };
    chats[index] = updated;
    json({ ok: true, sourceRevisions: sources(), chatDigests: { [chatId]: digest(updated) },
      chatMetadataShapes: { [chatId]: metadataShape(updated) } });
  } else if (url.pathname === "/api/app/checkpoints" && url.searchParams.get("projectRoot") === project) {
    json({ ok: true, count: checkpoints.length, checkpoints });
  } else if (url.pathname === "/api/app/session-handoff/fork" || url.pathname === "/api/app/session-handoff/send") {
    let raw = "";
    for await (const chunk of request) raw += chunk;
    const body = JSON.parse(raw);
    requests.push(body);
    if (url.pathname.endsWith("/send") && holdHandoff) {
      await new Promise((resolve) => { releaseHandoff = resolve; });
    }
    let child;
    if (url.pathname.endsWith("/fork")) {
      if (missingFork) {
        await new Promise(resolve => setTimeout(resolve, 100));
        return json({ok: true, chatId: "not-in-catalogue"});
      }
      const index = parent.items.findIndex((item) => item.id === body.messageId);
      const selected = parent.items[index];
      const copy = parent.items.slice(0, selected ? index + Number(selected.type === "agent") : undefined)
        .map(({ timeline, ...item }) => {
          if (item.type !== "agent") return { ...item, forkInherited: true };
          const publicMessages = (timeline || item.response.timeline).map(({ id, payload }) => ({
            id, phase: payload.phase, text: payload.summary,
          }));
          return { ...item, forkInherited: true, response: { ok: true, plan: { publicMessages, reply: publicMessages.at(-1).text } } };
        });
      const id = "branch-" + (body.messageId || "latest");
      child = { ...makeChat(id, "Fixture branch", copy), forkedFromChatId: parentId, forkSourceTitle: parent.title,
        forkPointMessageId: selected?.id || parent.items.at(-1).id,
        forkPointSeq: selected ? index + 1 : parent.items.length, forkInheritedItemCount: copy.length,
        forkCheckpointId: "checkpoint-before", ...(selected?.type === "user" ? { forkDraft: selected.text } : {}) };
    } else {
      child = makeChat("new-with-handoff", "Delivered handoff", [{
        id: "initial-handoff", type: "handoff_card", cardId: "fixture-card", handoffId: "fixture-handoff",
        kind: "handoff", initialHandoff: true, status: "materialized", sourceChatId: parentId,
        handoffSource: "user", summary: { goal: body.payload.goal },
      }], body.projectPath ?? project);
    }
    if (url.pathname.endsWith("/send") && omitCreatedHandoffChat) {
      json({ ok: true, chatId: "missing-created-handoff" });
      return;
    }
    chats.push(child);
    json({ ok: true, chatId: child.id, chatLink: `vrcforge://chat/${child.id}` });
  } else {
    unexpected.push(`${request.method} ${request.url}`);
    response.writeHead(404).end();
  }
});
await new Promise((done) => server.listen(0, "127.0.0.1", done));

let browser;
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage({ viewport: { width: 1100, height: 900 }, locale: "en-US" });
  page.setDefaultTimeout(6500);
  const origin = `http://127.0.0.1:${server.address().port}`;
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.route("**/*", (route) => route.request().url().startsWith(origin + "/") ? route.continue() : route.abort());
  await page.goto(origin);
  const waitChat = async (id) => {
    try {
      await page.waitForFunction((id) => document.querySelector("#current-chat")?.textContent === id && Boolean(document.querySelector("[data-conversation-item-id]")), id);
    } catch (cause) {
      const visible = await page.locator("#current-chat, #storage-error").allTextContents();
      throw new Error(`Expected ${id}. ${JSON.stringify({ visible, requests, errors, unexpected })}`, { cause });
    }
  };
  const row = (id) => page.locator(`[data-conversation-item-id="${id}"]`);
  const divider = page.locator("[data-chat-fork-boundary]");
  const parentLink = divider.getByRole("link", { name: "Forked from Fixture original" });
  const composer = page.locator("[data-vrcforge-composer-dropzone] textarea");
  await waitChat(parentId);
  await page.waitForFunction(() => window.handoffReady);
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("HeapProfiler.collectGarbage");
  assert.equal(await page.evaluate(() => Boolean(window.previousHandoffOwner.deref())), false,
    "reply must release the previous render's callbacks and task lists when the display chat stays the same");
  await cdp.detach();
  await page.getByRole("button", { name: "Options" }).click();
  await page.getByRole("menuitem", { name: "Fork from latest" }).click();
  await waitChat("branch-latest");
  assert.deepEqual(requests.at(-1), { sourceChatId: parentId });
  assert.equal(await page.locator("[data-fork-inherited]").count(), 4);
  assert.equal(await row("a2").innerText().then((text) => text.includes("Latest complete assistant answer.")), true);
  assert.equal(await parentLink.getAttribute("href"), `vrcforge://chat/${parentId}?msg=a2`);
  assert.deepEqual(await page.locator("[data-conversation-item-id], [data-chat-fork-boundary]").evaluateAll(nodes =>
    nodes.map(node => node.dataset.conversationItemId ?? "boundary")), ["u1", "a1", "u2", "a2", "boundary"]);
  await page.locator("[data-fork-checkpoint-change]").waitFor();
  assert.equal(await page.locator("[data-fork-checkpoint-change]").evaluate((node) => node.closest("[data-chat-history-scroll]") === null), true);
  await parentLink.click();
  await waitChat(parentId);
  await page.waitForFunction(() => document.querySelector('[data-conversation-item-id="a2"]')?.getAttribute("data-deep-link-highlight") === "true",
    null, { timeout: 6500 });
  const history = page.locator("[data-chat-history-scroll]");
  await history.evaluate((node) => { node.style.height = "190px"; node.style.maxHeight = "190px"; node.style.overflowY = "auto"; node.scrollTop = 0; node.dispatchEvent(new Event("scroll")); });
  await page.getByRole("button", { name: "Anchor latest message" }).click();
  await page.waitForFunction(() => document.querySelector('[data-conversation-item-id="a2"]')?.getAttribute("data-deep-link-highlight") === "true");
  assert.ok(await history.evaluate((node) => node.scrollTop > 0), "deep-link anchor scrolls the target into view");
  await page.waitForFunction(() => document.querySelector('[data-conversation-item-id="a2"]')?.getAttribute("data-deep-link-highlight") !== "true");
  await page.getByRole("button", { name: "Anchor missing message" }).click();
  await page.waitForFunction(() => document.querySelector("#missing-anchor-notices")?.textContent === "1");
  assert.equal(await page.locator("[data-chat-history-scroll] [data-deep-link-highlight='true']").count(), 0,
    "a missing anchor reports separately without highlighting or replacing chat content");

  checkpoints = [];
  await row("a1").getByRole("button", { name: "Fork from this message" }).click();
  await waitChat("branch-a1");
  assert.deepEqual(requests.at(-1), { sourceChatId: parentId, messageId: "a1" });
  assert.equal(await row("a1").count(), 1);
  assert.match(await row("a1").innerText(), /Prior public assistant answer/);
  assert.equal(await row("u2").count(), 0);
  assert.equal(await composer.inputValue(), "");
  await page.locator("[data-fork-checkpoint-change]").waitFor();
  assert.equal(await row("u1").getByRole("button", { name: "Edit" }).count(), 0);
  assert.equal(await row("a1").getByRole("button", { name: "Retry" }).count(), 0);
  await parentLink.click();
  await waitChat(parentId);

  assert.equal(await row("u2").getByRole("button", { name: "Fork from this message" }).count(), 0);
  await page.evaluate((chatId) => window.openFixtureChatLink(`vrcforge://fork/${chatId}?at=u2`), parentId);
  await waitChat("branch-u2");
  assert.deepEqual(requests.at(-1), { sourceChatId: parentId, messageId: "u2" });
  assert.equal(await row("u2").count(), 0);
  assert.equal(await composer.inputValue(), originalDraft);
  await page.evaluate(() => localStorage.clear());
  await page.reload();
  await waitChat("branch-u2");
  await parentLink.waitFor();
  assert.equal(await row("a1").count(), 1);
  assert.equal(await composer.inputValue(), originalDraft, "cold storage history rehydrates the exact source text");
  await composer.fill("");
  await page.reload();
  await waitChat("branch-u2");
  assert.equal(await composer.inputValue(), "", "a deliberately cleared fork draft stays clear");
  await parentLink.click();
  await waitChat(parentId);

  await page.getByRole("button", { name: "Open handoff" }).click();
  const handoffForm = page.locator("[data-session-handoff-send]");
  await handoffForm.getByRole("combobox").click();
  await page.getByRole("option", { name: "New conversation", exact: true }).click();
  await handoffForm.getByRole("combobox").last().click();
  await page.getByRole("option", { name: "Other fixture project", exact: true }).click();
  const handoffText = "Continue after the design review.\nUse the saved decisions.";
  await handoffForm.locator("textarea").fill(handoffText);
  await handoffForm.getByRole("button", { name: "Create with handoff" }).click();
  await waitChat("new-with-handoff");
  assert.equal(requests.at(-1).targetChatId, undefined);
  assert.equal(requests.at(-1).projectPath, otherProject);
  assert.equal(requests.at(-1).payload.goal, handoffText);
  assert.equal(await page.locator("#current-project").innerText(), otherProject);
  const card = page.locator("[data-initial-handoff]");
  assert.equal(await card.locator("p").textContent(), handoffText);
  assert.match(await card.innerText(), /Human handoff/);
  assert.equal(await card.getByRole("link").getAttribute("href"), `vrcforge://chat/${parentId}`);
  assert.equal(await page.locator("[data-user-message-bubble]").count(), 0);
  assert.equal(await composer.inputValue(), "");
  assert.equal(await page.evaluate(() => window.sent || 0), 0);
  assert.equal(JSON.stringify(parent), parentBefore);
  assert.equal(await page.locator("#storage-error").innerText(), "");
  await composer.fill("First manual reply");
  await page.locator("[data-composer-send]").click();
  assert.deepEqual(await page.evaluate(() => [window.sent, window.lastSubmission]),
    [1, ["new-with-handoff", "First manual reply"]], "only manual input submits to the new conversation");
  assert.equal(JSON.stringify(parent), parentBefore);
  await card.getByRole("link").click();
  await waitChat(parentId);
  assert.equal(await page.locator("#view-only").innerText(), parentId);
  await page.getByRole("button", { name: "Open handoff" }).click();
  if (!await handoffForm.getByRole("button", { name: "Create with handoff" }).count()) {
    await handoffForm.getByRole("combobox").first().click();
    await page.getByRole("option", { name: "New conversation", exact: true }).click();
  }
  const delayedText = "Create a handoff whose target cannot be opened.";
  await handoffForm.locator("textarea").fill(delayedText);
  holdHandoff = true;
  omitCreatedHandoffChat = true;
  const beforeDelayedHandoff = requests.length;
  const sendRequest = page.waitForRequest((entry) => entry.url().endsWith("/api/app/session-handoff/send"));
  await handoffForm.getByRole("button", { name: "Create with handoff" }).click();
  await sendRequest;
  await page.evaluate(() => window.openFixtureChatLink(`vrcforge://chat/branch-latest`));
  await waitChat("branch-latest");
  assert.equal(typeof releaseHandoff, "function");
  releaseHandoff();
  holdHandoff = false;
  await page.waitForFunction(() => window.lastHandoffOpen === "missing-created-handoff");
  assert.equal(await page.locator("#storage-error").innerText(), "", "late navigation errors must not surface in another chat");
  assert.equal(await page.locator("#current-chat").innerText(), "branch-latest",
    "a delayed creation receipt cannot navigate away from the chat opened while the request was pending");
  assert.equal(requests.slice(beforeDelayedHandoff).length, 1,
    "a created target that cannot be opened is not retried as a second handoff");
  await page.evaluate((id) => window.openFixtureChatLink("vrcforge://chat/" + id), parentId);
  await waitChat(parentId);
  missingFork = true;
  const beforeFork = requests.length;
  await page.evaluate(id => window.forkTwice(id), parentId);
  await page.getByText("The new conversation was created. Open it from the chat list.", {exact:true}).waitFor();
  assert.deepEqual(requests.slice(beforeFork), [{ sourceChatId: parentId }]);
  assert.equal(await page.locator("#current-chat").innerText(), parentId);
  assert.equal(await page.locator("#view-only").innerText(), parentId, "a failed fork open cannot select the linked Unity project");
  assert.deepEqual(unexpected, []);
  assert.deepEqual(errors, []);
  console.log("PASS Edge one-step handoff, fork cuts, parent deep link, checkpoint notice, and cold draft reload");
} finally {
  releaseHandoff?.();
  await browser?.close();
  server.closeAllConnections();
  await new Promise((done) => server.close(done));
}
