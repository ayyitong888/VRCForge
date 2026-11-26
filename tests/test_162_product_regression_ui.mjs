import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { resolve } from "node:path";

const root = resolve(import.meta.dirname, "..");
const read = (path) => readFile(resolve(root, path), "utf8");

const [app, workspace, composer, workbench, runtimeSidebar, appSidebar, workspaceHeader, subAgentSidebar] = await Promise.all([
  read("src/App.tsx"),
  read("src/components/chat/chat-workspace.tsx"),
  read("src/components/chat/composer.tsx"),
  read("src/components/runtime/project-workbench-sections.tsx"),
  read("src/components/runtime/runtime-sidebar.tsx"),
  read("src/components/sidebar/app-sidebar.tsx"),
  read("src/components/workspace/workspace-header.tsx"),
  read("src/components/subagents/sub-agent-sidebar.tsx"),
]);

// Goal is absent when inactive, appears directly above the composer when
// active, and remains controllable through both the user slash path and the
// Agent-owned Goal API/tool path.
assert.match(workspace, /const activeGoalBar = activeGoal \? \(/);
assert.match(workspace, /data-chat-active-goal/);
assert.match(workspace, /\{activeGoalBar\}/);
assert.match(app, /message === "\/goal" \|\| message\.startsWith\("\/goal "\)/);
assert.match(app, /createAgentGoal\(/);
assert.doesNotMatch(workbench, /AgentGoalManagement|WorkflowManagement/);
assert.match(workspace, /data-chat-active-goal-elapsed/);
assert.match(workspace, /formatGoalElapsed\(goalElapsedSeconds\)/);
assert.match(workspace, /t\("goal\.elapsed", \{ time: formatGoalElapsed/);
assert.match(workspace, /window\.setInterval\(\(\) => setGoalLocalTick/);

// Only the top-right titlebar / workspace header owns left & right collapse toggles;
// sidebars themselves do not duplicate inner collapse buttons or detached rails.
assert.doesNotMatch(appSidebar, /PanelLeftClose|data-vrcforge-left-sidebar-collapse/);
assert.doesNotMatch(runtimeSidebar, /PanelRightClose|PanelRightOpen/);
assert.doesNotMatch(app, /data-vrcforge-right-sidebar-restore/);
assert.match(workspaceHeader, /data-vrcforge-left-sidebar-toggle/);
assert.match(workspaceHeader, /data-vrcforge-right-sidebar-toggle/);

// Long conversations expose an explicit jump-to-bottom affordance.
assert.match(workspace, /data-chat-scroll-to-bottom/);
assert.match(workspace, /onClick=\{onScrollToBottom\}/);
assert.match(app, /const conversationScroll = useConversationScroll\(/);
assert.match(app, /conversationScroll\.onScroll\(/);
assert.match(app, /showScrollToBottom=\{!conversationScroll\.pinned\}/);
assert.match(app, /onScrollToBottom=\{conversationScroll\.scrollToBottom\}/);

// The toolbar may truncate visually. Its model settings control and DOM text
// still expose the complete Unicode provider/model identity.
assert.match(composer, /\.join\(" · "\)/);
assert.match(composer, /break-words/);
assert.match(composer, /aria-label=\{t\("provider\.changeModel", \{ model: providerModelLabel \}\)\}/);
assert.match(composer, /\{providerModelLabel\}\s*<\/button>/);

// General projects follow the compact Cowork hierarchy; Unity keeps its
// environment-specific surface.
assert.match(workbench, /title=\{isUnityProject \? t\("workspace\.todo"\) : t\("workspace\.progress"\)\}/);
assert.match(app, /<SubAgentSidebar\b/);
assert.match(subAgentSidebar, /aria-label=\{t\("workspace\.subAgents"\)\}/);
assert.match(workbench, /title=\{workspaceSectionTitle\}/);
assert.match(workbench, /attachmentCount > 0 \? \(/);
assert.match(workbench, /title=\{t\("workspace\.sources"\)\}/);
assert.doesNotMatch(workbench, /title=\{t\("workspace\.context"\)\}/);

console.log("1.6.2 product regression UI contracts: ok");
