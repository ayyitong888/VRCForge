import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const projects = [
  { name: "Avatar", path: "D:/fixture/old/Avatar", projectType: "unity" },
  { name: "Avatar", path: "D:/fixture/keep/Avatar", projectType: "unity" },
  { name: "Residual", path: "D:/fixture/Residual", projectType: "unity", directoryState: "incomplete" },
];
const [target, retained, residual] = projects;
const orphan = { name: "Orphan", path: "D:/fixture/Orphan", projectType: "unity" };
const staleCustomPath = "D:/fixture/RemovedCustomProject";
const rebuilt = { name: "internal test", path: "E:/fixture/projects/internal test", projectType: "unity" };
const otherHidden = { ...rebuilt, path: "D:/fixture/internal test" };
let rebuiltRegistered = false;
const removedProjects = new Set();
const requests = [];
const chatWrites = [];
const recoveries = [
  { id: "old-write", projectRoot: target.path, status: "partial", operationLabel: "Old project write" },
  { id: "retained-write", projectRoot: retained.path, status: "unknown", operationLabel: "Retained project write" },
  { id: "global-write", status: "restore_failed", operationLabel: "Global write" },
].map((item) => ({ ...item, needsUserAttention: true }));
const chats = [...projects, orphan].map((project, index) => ({
  id: `chat-${index}`, sessionId: `session-${index}`, title: `Conversation ${index}`,
  projectPath: project.path, projectType: "unity", items: [],
  createdAt: "2026-01-01T00:00:00Z", updatedAt: "2026-01-01T00:00:00Z",
}));

const bundle = await build({
  stdin: {
    resolveDir: process.cwd(), loader: "tsx",
    contents: `
      import React, {useMemo, useState} from "react";
      import {createRoot} from "react-dom/client";
      import i18n from "i18next";
      import {initReactI18next} from "react-i18next";
      import en from "./src/locales/en-US.json";
      import {AppSidebar} from "./src/components/sidebar/app-sidebar";
      import {RecoveryAttentionBanner} from "./src/components/checkpoints/recovery-attention-banner";
      import {SidebarMenus} from "./src/components/sidebar/sidebar-menus";
      import {projectDeleteDialogMode, useProjectManagement} from "./src/hooks/use-project-management";
      import {useChatSessions} from "./src/hooks/use-chat-sessions";
      import {useCheckpointWorkspaceController} from "./src/hooks/use-checkpoint-workspace-controller";
      import {normalizeProjectPathKey} from "./src/lib/project-path";
      await i18n.use(initReactI18next).init({lng:"en-US",resources:{"en-US":{translation:en}}});
      const projects = window.fixtureProjects;
      const noop = () => {};
      function Fixture(){
        const [activeProjectPath,setActiveProjectPath] = useState(window.fixtureSelectedProject);
        const [discovery,setDiscovery] = useState(projects);
        const [projectScanStartedAt,setProjectScanStartedAt] = useState();
        const management = useProjectManagement({
          endpoint:location.origin, runtimeConnected:true, activeProjectPath, projects:discovery, projectScanStartedAt, projectCatalogueReady:true,
          refresh:async()=>{}, startRuntime:async()=>null, setError:noop,
          onProjectAdded:noop, onActiveProjectHidden:noop,
        });
        const paths = useMemo(()=>management.projectItems.map(project=>project.path),[management.projectItems]);
        const sessions = useChatSessions({
          endpoint:location.origin, runtimeConnected:true, projectPrefsReady:management.projectPrefsReady,
          projectPaths:paths, customProjectPaths:management.projectPrefs.customPaths,
          activeProjectPath, setActiveProjectPath, activeView:"chat", setActiveView:noop,
          setError:noop, expandProjectGroup:noop, initialChatState:{chats:[],activeChatId:"chat-0"},
        });
        const recovery = useCheckpointWorkspaceController({
          endpoint:location.origin, runtimeConnected:true, activeView:"chat", activeProjectPath,
          setActiveView:noop, refresh:async()=>{}, startRuntime:async()=>null, setError:noop,
        });
        const sidebarProjects = management.sidebarProjectsForChats(sessions.sidebarChats);
        return <>
          <RecoveryAttentionBanner recoveries={recovery.workspaceRecoveries} busyId=""
            developerOptionsEnabled
            onPreviewRecovery={noop} onRecheckRecovery={noop} onResolveRecovery={noop} onOpenCheckpoints={noop} />
          <button onClick={() => void recovery.loadInterruptedRecoveries()}>Refresh recoveries</button>
          <output hidden data-testid="recovery-history">{recovery.interruptedRecoveries.map(({id, status}) => id + ":" + status).join(",")}</output>
          <button onClick={()=>setProjectScanStartedAt(new Date(Date.now()+1000).toISOString())}>
            Refresh discovered projects
          </button>
          <button onClick={()=>setProjectScanStartedAt(undefined)}>Start next scan</button>
          <button onClick={async()=>{
            window.__TAURI_INTERNALS__ = { invoke: async (command, args) => {
              if (command !== "create_unity_project") throw new Error("Unexpected desktop command");
              const response = await fetch("/mock-desktop-create", {method:"POST", body:JSON.stringify(args.request)});
              return response.json();
            } };
            try {
              const {projectPath} = await management.createProjectFromTemplate({name:"internal test",parentPath:"E:/fixture/projects",templatePath:"D:/templates/Avatar"});
              setActiveProjectPath(projectPath);
            } finally { delete window.__TAURI_INTERNALS__; }
          }}>Rebuild hidden project</button>
          <button onClick={()=>{
            setDiscovery([...discovery,window.fixtureRebuiltProject]);
            setProjectScanStartedAt(new Date(Date.now()+1000).toISOString());
          }}>Finish rebuild scan</button>
          <AppSidebar activeView="chat" activeChatId={sessions.activeChatId} activeProjectPath={activeProjectPath}
            desktopWindow runtimeConnected projectItems={sidebarProjects} chatSidebar={sessions.chatSidebar}
            backgroundGoalUnreadByChat={{}} collapsedProjects={management.collapsedProjects}
            pinnedProjectSet={management.pinnedProjectSet} projectDisplayName={management.projectDisplayName}
            onSelectProject={sessions.selectProject}
            onProjectMenu={(projectPath,event)=>{
              event.stopPropagation();
              management.setProjectMenu({projectPath,x:20,y:window.innerHeight-20});
            }} />
          <div data-testid="active">{activeProjectPath}</div>
          <div data-testid="chats">{sessions.sidebarChats.map(chat=>chat.id).join(",")}</div>
          <SidebarMenus projectMenu={management.projectMenu} chatMenu={null} selectionMenu={null}
            deleteTargetId="" chats={sessions.sidebarChats} customPathSet={management.customPathSet}
            collapsedProjects={management.collapsedProjects} pinnedProjectSet={management.pinnedProjectSet}
            selectionMenuRef={null} onCloseProjectMenu={()=>management.setProjectMenu(null)}
            onTogglePinProject={noop} onOpenProjectFolder={noop} onNewConversation={noop}
            onStartRenameProject={noop} onToggleProjectCollapse={noop} onArchiveProjectChats={noop}
            onHideProject={noop} onRemoveCustomProject={noop} onAskInNewSession={noop}
            onAddSelectionToComposer={noop} onCloseChatMenu={noop} onTogglePinChat={noop}
            onToggleTestChat={noop} onStartRenameChat={noop} onDeleteChat={noop}
            onCancelDeleteChat={noop} onConfirmDeleteChat={noop}
            getProjectDeleteDialogMode={path=>projectDeleteDialogMode(sidebarProjects.find(project=>
              normalizeProjectPathKey(project.path) === normalizeProjectPathKey(path)
            ))}
            onRecycleProject={async(path,confirmation,unregisterOnly)=>{
              const result = await sessions.recycleProjectWithChats(path,()=>{
                window.__TAURI_INTERNALS__ = { invoke: async (command, args) => {
                  if (command !== "recycle_project") throw new Error("Unexpected desktop command");
                  const response = await fetch("/mock-desktop-recycle", {
                    method:"POST", body:JSON.stringify(args.request),
                  });
                  const payload = await response.json();
                  if (!response.ok) throw new Error(payload.detail);
                  return payload;
                } };
                try { return management.recycleProject(path,confirmation,unregisterOnly); }
                finally { delete window.__TAURI_INTERNALS__; }
              },unregisterOnly);
              window.cleanupWarning = result.cleanupWarning;
            }}
          />
        </>;
      }
      createRoot(document.getElementById("root")).render(<Fixture/>);
    `,
  },
  bundle: true, write: false, format: "esm", jsx: "automatic",
  define: { "process.env.NODE_ENV": '"test"' },
});

function json(res, status, body) {
  res.writeHead(status, { "Content-Type": "application/json" });
  res.end(JSON.stringify(body));
}

const server = createServer(async (req, res) => {
  const url = new URL(req.url, "http://localhost");
  if (url.pathname === "/fixture.js") {
    res.setHeader("Content-Type", "text/javascript");
    res.end(bundle.outputFiles[0].text);
  } else if (url.pathname === "/api/app/projects/prefs") {
    const customProjects = [{ path: staleCustomPath, projectType: "unity" }];
    if (!removedProjects.has(residual.path)) customProjects.push({ path: residual.path, projectType: "unity" });
    if (rebuiltRegistered) customProjects.push({ path: rebuilt.path, projectType: "unity" });
    const hiddenPaths = rebuiltRegistered ? [otherHidden.path] : [rebuilt.path, otherHidden.path];
    json(res, 200, { customPaths: customProjects.map(({ path }) => path), customProjects, hiddenPaths });
  } else if (url.pathname === "/api/app/chats" && req.method === "GET") {
    const visible = chats.filter((chat) => !removedProjects.has(chat.projectPath));
    if (url.searchParams.get("catalog") === "1") {
      const entries = visible.map(({ items, ...chat }) => ({
        ...chat, sourceProjectPath: chat.projectPath, sourceStoreId: chat.id,
      }));
      json(res, 200, { ok: true, entries, sources: [], pendingChatIds: [], recoveries: [] });
    } else {
      const chat = visible.find(({ id }) => url.searchParams.get("chatId") === id);
      json(res, 200, {
        ok: true, chats: chat ? [chat] : [], chatDigests: {}, chatMetadataShapes: {},
        hasOlder: false, nextBefore: null,
      });
    }
  } else if (url.pathname === "/api/app/recoveries") {
    const root = url.searchParams.get("projectRoot");
    const visible = recoveries.filter((row) => !root || !row.projectRoot || row.projectRoot === root);
    json(res, 200, { ok: true, recoveries: visible });
  } else if (url.pathname === "/mock-desktop-recycle" && req.method === "POST") {
    let raw = "";
    for await (const data of req) raw += data;
    const body = JSON.parse(raw);
    requests.push(body);
    if (requests.length === 1) {
      json(res, 409, { detail: "Close Unity Editor before deleting this project." });
    } else if (body.path === target.path) {
      removedProjects.add(body.path);
      json(res, 200, { ok: true, path: body.path, deletionMode: "permanent", cleanupWarning: "Some staged files remain." });
    } else {
      removedProjects.add(body.path);
      json(res, 200, { ok: true, path: body.path, deletionMode: "unregistered", cleanupWarning: "Files remaining in the folder were kept." });
    }
  } else if (url.pathname === "/mock-desktop-create" && req.method === "POST") {
    let raw = "";
    for await (const data of req) raw += data;
    const { name, parentPath } = JSON.parse(raw);
    assert.equal(parentPath + "/" + name, rebuilt.path);
    rebuiltRegistered = true;
    json(res, 200, { ok: true, projectPath: rebuilt.path, catalogs: [] });
  } else if (url.pathname === "/api/app/chats/single" && req.method === "POST") {
    chatWrites.push(url.pathname);
    json(res, 500, { detail: "Unexpected chat write" });
  } else if (url.pathname === "/") {
    res.setHeader("Content-Type", "text/html");
    const discovery = [...projects, otherHidden, ...(rebuiltRegistered ? [rebuilt] : [])].filter((project) => !removedProjects.has(project.path));
    const selectedProject = removedProjects.has(target.path) ? "" : target.path;
    res.end(`<div id="root"></div><script>window.fixtureProjects=${JSON.stringify(discovery)};window.fixtureRebuiltProject=${JSON.stringify(rebuilt)};window.fixtureSelectedProject=${JSON.stringify(selectedProject)}</script><script type="module" src="/fixture.js"></script>`);
  } else {
    json(res, 404, {});
  }
});

let browser;
try {
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage();
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.waitForFunction(() => document.querySelector('[data-testid="chats"]').textContent.includes("chat-1"));
  const banner = page.locator("[data-vrcforge-recovery-attention-banner]");
  const oldWrite = banner.getByText("Old project write", { exact: true });
  const retainedWrite = banner.getByText("Retained project write", { exact: true });
  const globalWrite = banner.getByText("Global write", { exact: true });
  await oldWrite.waitFor();
  assert.equal(await retainedWrite.count(), 0);
  const projectRow = (project) => page.locator(`[data-vrcforge-project-path="${project.path}"]`);
  assert.equal(await projectRow({ path: staleCustomPath }).isVisible(), false);
  const openDialog = async (project = target) => {
    await projectRow(project).getByRole("button", { name: "Project menu" }).click({ timeout: 2000 });
    await page.getByRole("menuitem", { name: "Delete Project" }).click();
    await dialog.waitFor({ state: "visible" });
  };
  const dialog = page.getByRole("dialog", { name: "Delete Project" });
  const input = dialog.getByLabel("Type DeLeTe exactly to confirm deletion.");
  const confirm = dialog.getByRole("button", { name: "Delete Project" });
  await openDialog();
  assert.equal(await dialog.getByText(target.path).isVisible(), true);
  assert.match(await dialog.textContent(), /too large or the Recycle Bin is unavailable, it will be permanently deleted without a backup/);
  assert.equal(await confirm.isDisabled(), true);
  for (const value of ["delete", "DELETE", "Delete", "DeLeTe "]) {
    await input.fill(value);
    await input.press("Enter");
    assert.equal(await confirm.isDisabled(), true);
  }
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await dialog.waitFor({ state: "hidden" });
  assert.deepEqual(requests, []);

  await openDialog();
  await input.fill("DeLeTe");
  await confirm.evaluate((button) => { button.click(); button.form.requestSubmit(); });
  assert.deepEqual(requests, []);
  await confirm.click();
  await dialog.getByRole("alert").waitFor();
  assert.match(await dialog.getByRole("alert").textContent(), /Close Unity Editor/);
  assert.equal(await confirm.isDisabled(), true);
  assert.equal(await page.getByTestId("active").textContent(), target.path);
  assert.match(await page.getByTestId("chats").textContent(), /chat-0/);
  assert.equal(await oldWrite.isVisible(), true);
  await input.fill("DeLeTe");
  await confirm.click();
  await dialog.waitFor({ state: "hidden" });
  await projectRow(target).waitFor({ state: "hidden" });
  assert.equal(await projectRow(retained).isVisible(), true);
  assert.equal(await page.getByTestId("active").textContent(), "");
  assert.equal(await page.getByTestId("chats").textContent(), "chat-1,chat-2,chat-3");
  await page.waitForFunction(() => document.querySelector('[data-testid="recovery-history"]').textContent
    === "old-write:partial,retained-write:unknown,global-write:restore_failed");
  assert.equal(await oldWrite.count(), 0, "project recovery leaked into the projectless workspace");
  assert.equal(await retainedWrite.count(), 0);
  assert.equal(await globalWrite.isVisible(), true);
  const recoveryRefresh = page.waitForResponse((response) => new URL(response.url()).pathname === "/api/app/recoveries");
  await page.getByRole("button", { name: "Refresh recoveries" }).click();
  assert.equal((await (await recoveryRefresh).json()).recoveries[0].status, "partial");
  assert.equal(await oldWrite.count(), 0);
  await projectRow(retained).getByRole("button", { name: "Avatar", exact: true }).click();
  await retainedWrite.waitFor();
  assert.equal(await oldWrite.count(), 0);
  assert.equal(await globalWrite.isVisible(), true);
  assert.equal(await page.evaluate(() => window.cleanupWarning), "Some staged files remain.");
  assert.deepEqual(requests, [
    { path: target.path, confirmation: "DeLeTe" }, { path: target.path, confirmation: "DeLeTe" },
  ]);
  assert.deepEqual(chatWrites, []);
  await page.getByRole("button", { name: "Refresh discovered projects" }).click();
  await projectRow(target).waitFor({ state: "visible", timeout: 2000 });
  await page.getByRole("button", { name: "Start next scan" }).click();
  assert.equal(await projectRow(target).isVisible(), true);
  assert.equal(await page.getByTestId("chats").textContent(), "chat-1,chat-2,chat-3");
  console.log("PASS project recycle dialog and rediscovery of a project recreated at the same path");

  await openDialog(residual);
  assert.match(await dialog.textContent(), /Any remaining files stay in place/);
  await input.fill("DeLeTe");
  await confirm.click();
  await dialog.waitFor({ state: "hidden" });
  assert.equal(await page.evaluate(() => window.cleanupWarning), "Files remaining in the folder were kept.");
  await page.getByRole("button", { name: "Refresh discovered projects" }).click();
  assert.equal(await projectRow(residual).isVisible(), false);
  assert.equal(await page.getByTestId("chats").textContent(), "chat-1,chat-3");

  await projectRow(orphan).getByRole("button", { name: "Conversation 3" }).waitFor();
  await openDialog(orphan);
  await input.fill("DeLeTe");
  await confirm.click();
  await dialog.waitFor({ state: "hidden" });
  assert.equal(await projectRow(orphan).isVisible(), false);
  assert.equal(await page.getByTestId("chats").textContent(), "chat-1");
  assert.deepEqual(requests.slice(2), [
    { path: residual.path, confirmation: "DeLeTe", unregisterOnly: true }, { path: orphan.path, confirmation: "DeLeTe" },
  ]);
  assert.deepEqual(chatWrites, []);
  await page.reload();
  await projectRow(retained).waitFor();
  await page.waitForFunction(() => document.querySelector('[data-testid="chats"]').textContent === "chat-1");
  await globalWrite.waitFor();
  assert.equal(await oldWrite.count(), 0);
  assert.equal(await projectRow(residual).isVisible(), false);
  assert.equal(await projectRow(orphan).isVisible(), false);
  console.log("PASS residual and orphan project unregistration through the sidebar");

  assert.equal(await projectRow(rebuilt).count(), 0);
  assert.equal(await projectRow(otherHidden).count(), 0);
  await page.getByRole("button", { name: "Rebuild hidden project" }).click();
  await projectRow(rebuilt).waitFor({ timeout: 2000 });
  assert.equal(await projectRow(otherHidden).count(), 0);
  await page.waitForFunction((otherPath) => {
    const cached = JSON.parse(localStorage.getItem("vrcforge_project_prefs_cache") || "{}");
    return cached.hiddenPaths?.length === 1 && cached.hiddenPaths[0] === otherPath;
  }, otherHidden.path);
  await page.getByRole("button", { name: "Finish rebuild scan" }).click();
  assert.equal(await projectRow(rebuilt).count(), 1);
  await page.reload();
  await projectRow(rebuilt).waitFor();
  assert.equal(await projectRow(otherHidden).count(), 0);
  console.log("PASS confirmed template rebuild appears before scan and after reload without revealing another same-name folder");
} finally {
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
}
