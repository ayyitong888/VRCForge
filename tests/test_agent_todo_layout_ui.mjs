import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { resolve } from "node:path";

const root = resolve(import.meta.dirname, "..");
const [app, sidebar, sections, todo, runtimeUi, activity, appSidebar, workspaceHeader, dashboard, zhCN, enUS] = await Promise.all([
  readFile(resolve(root, "src", "App.tsx"), "utf8"),
  readFile(resolve(root, "src", "features", "runtime", "runtime-sidebar.tsx"), "utf8"),
  readFile(resolve(root, "src", "components", "runtime", "project-workbench-sections.tsx"), "utf8"),
  readFile(resolve(root, "src", "components", "runtime", "agent-todo-panel.tsx"), "utf8"),
  readFile(resolve(root, "src", "components", "runtime", "runtime-sidebar-ui.tsx"), "utf8"),
  readFile(resolve(root, "src", "components", "runtime", "runtime-activity-panel.tsx"), "utf8"),
  readFile(resolve(root, "src", "components", "sidebar", "app-sidebar.tsx"), "utf8"),
  readFile(resolve(root, "src", "components", "workspace", "workspace-header.tsx"), "utf8"),
  readFile(resolve(root, "backend/host/register_controls.py"), "utf8"),
  readFile(resolve(root, "src", "locales", "zh-CN.json"), "utf8"),
  readFile(resolve(root, "src", "locales", "en-US.json"), "utf8"),
]);

assert.match(todo, /data-vrcforge-agent-todo/);
assert.match(todo, /workspace\.todo/);
assert.match(todo, /progress\.map/);
assert.match(todo, /progress\.map\(\(item, index\)/);
assert.match(todo, /index \+ 1/);
assert.match(todo, /<ol\b/);
assert.match(todo, /<li/);
assert.match(todo, /"blocked", \{ icon: Pause, label: "workspace\.progressBlocked"/);
assert.match(todo, /"failed", \{ icon: CircleAlert/);
assert.match(todo, /"completed", \{ icon: Check/);
assert.match(todo, /role="img" aria-label=\{label\}/);
assert.match(todo, /aria-current=\{active \? "step" : undefined\}/);
assert.doesNotMatch(todo, /text-red-/);
assert.doesNotMatch(todo, /item\.summary/);
assert.match(runtimeUi, /data-app-tooltip=\{label\}/);
assert.match(runtimeUi, /data-app-tooltip=\{value\}/);
assert.match(runtimeUi, /data-app-tooltip=\{value \? `\$\{label\}: \$\{value\}` : label\}/);
assert.match(sidebar, /<AgentTodoPanel progress=\{agentProgress\}/);
assert.match(sidebar, /data-vrcforge-project-workbench/);
assert.match(sidebar, /data-vrcforge-environment-status=\{projectWorkspace \? undefined : true\}/);
assert.match(sections, /title=\{isUnityProject \? t\("workspace\.todo"\) : t\("workspace\.progress"\)\}/);
assert.match(sections, /title=\{workspaceSectionTitle\}/);
assert.match(sections, /attachmentCount > 0 \? \(/);
assert.match(sections, /title=\{t\("workspace\.sources"\)\}/);
assert.ok(
  sections.indexOf('title={isUnityProject ? t("workspace.todo") : t("workspace.progress")}') > -1,
  "Project workbench Progress/TODO title should exist",
);
assert.match(sections, /\{subAgentPanel \? <div data-vrcforge-project-sub-agents>\{subAgentPanel\}<\/div> : null\}/);
assert.ok(sections.indexOf("data-vrcforge-project-sub-agents") < sections.indexOf("title={workspaceSectionTitle}"),
  "Sub Agents must appear before the workspace/environment section");
assert.ok(
  sections.indexOf('title={workspaceSectionTitle}') < sections.indexOf('title={t("workspace.sources")}'),
  "Workspace/environment must appear before conditional attachment sources",
);
assert.match(sections, /subAgentPanel/);
assert.match(sections, /userAttachmentSources/);
assert.doesNotMatch(sections, /hasEnvironmentAttention/);
assert.doesNotMatch(sections, /hasStartupIssue/);
assert.doesNotMatch(sections, /openDoctor/);
assert.doesNotMatch(sections, /data-vrcforge-project-environment-doctor/);
assert.match(appSidebar, /onOpenDoctor/);
assert.match(appSidebar, /sidebar\.doctor/);
assert.match(workspaceHeader, /onOpenDoctor/);
assert.match(workspaceHeader, /showDoctorStartupPrompt/);
assert.match(workspaceHeader, /onClick=\{onOpenDoctor\}/);
assert.doesNotMatch(sidebar, /hasEnvironmentAttention/);
assert.doesNotMatch(sidebar, /hasStartupIssue/);
assert.doesNotMatch(sidebar, /openDoctor/);
assert.doesNotMatch(sidebar, /sidebar\.doctor/);
assert.doesNotMatch(sidebar, /\{hasEnvironmentAttention \|\| hasStartupIssue \? \(/);
const todoTitleIndex = sections.indexOf('title={isUnityProject ? t("workspace.todo") : t("workspace.progress")}');
const embeddedTodoIndex = sections.indexOf("<AgentTodoPanelEmbedded progress={agentProgress}");
const projectTodoBlock = sections.slice(todoTitleIndex, sections.indexOf("data-vrcforge-project-sub-agents"));
assert.ok(todoTitleIndex >= 0 && embeddedTodoIndex > todoTitleIndex, "Project TODO should use embedded component");
assert.ok(
  embeddedTodoIndex < sections.indexOf("data-vrcforge-project-sub-agents"),
  "Embedded TODO should appear before the optional Sub Agents panel",
);
assert.ok(
  projectTodoBlock.indexOf("<AgentTodoPanel progress={agentProgress}") === -1,
  "Project-workbench TODO should not reuse full panel in todo section",
);
assert.doesNotMatch(sidebar, /activityPanel=\{/);
assert.match(sections, /workspaceSummary/);
assert.match(sections, /workspaceChangedFiles/);
assert.doesNotMatch(sections, /title=\{t\("workspace\.context"\)\}/);
assert.doesNotMatch(sidebar, /GitBranch|workspace\.changedFiles|workspaceDiff|filesSeen|workspaceDiffStatus/);
assert.match(app, /agentProgress=\{agentProgress\}/);
assert.match(app, /const projectChatWorkspace = activeView === "chat" && Boolean\(activeChat\?\.projectPath\)/);
assert.match(app, /projectWorkspace=\{projectChatWorkspace\}/);
assert.match(app, /subAgentPanel=\{activeView === "chat" \? subAgentActivityPanel : undefined\}/);
assert.match(app, /<SubAgentPanel\s+tasks=\{activeSubAgentTasks\}/);
const subAgents = await readFile(resolve(root, "src/components/subagents/sub-agent-panel.tsx"), "utf8");
assert.match(subAgents, /const title = t\("workspace\.subAgents"\)/);
assert.match(subAgents, /<RuntimeSection title=\{title\}[\s\S]*?count=\{threads\.length\}/s);
assert.match(app, /userAttachmentSources=\{userAttachmentSources\}/);
assert.match(app, /messageId: item\.id/);
assert.match(app, /attachment,/);
assert.match(app, /onLocateUserAttachmentSource=\{locateUserAttachmentSource\}/);
assert.match(app, /onOpenUserAttachmentSource=\{openUserAttachmentSource\}/);
assert.match(sections, /onLocateUserAttachmentSource\(source\)/);
assert.match(sections, /onOpenUserAttachmentSource\(source\)/);
assert.match(sections, /onLocateUserAttachmentSource && source\.messageId/, "Locate must not be shown for a compacted source whose owning message no longer exists");
assert.match(sections, /source\.attachment\?\.dataUrl && source\.attachment\.type\.startsWith\("image\/"\)/, "Open is only available for attachments that have a real inline image preview");
assert.doesNotMatch(app, /RuntimeActivityPanel|runtimeActivityPanel|activityPanel=\{/);
assert.match(app, /runtimeRuns=\{runtimeRuns\}/);
assert.match(app, /onSaveOperationAsSkill=\{\(summary\) => void openSkillsWithCapturedPath\(summary\)\}/);
assert.doesNotMatch(app, /runtimeActivityCount=/);
assert.doesNotMatch(app, /subAgentCount=/);
const chatWorkspaceInvocation = app.slice(app.indexOf("<ChatWorkspace"), app.indexOf("\n            />", app.indexOf("<ChatWorkspace")));
assert.doesNotMatch(chatWorkspaceInvocation, /subAgentPanel=/);
assert.match(app, /userAttachmentSources=\{userAttachmentSources\}/);
assert.doesNotMatch(activity, /data-vrcforge-current-progress/);
assert.doesNotMatch(activity, /progress:\s*AgentProgress\[\]/);
assert.doesNotMatch(activity, /<RuntimeSection title=\{t\("workspace\.runLedger"\)\}/);

for (const tool of [
  "vrcforge_progress_list",
  "vrcforge_progress_replace",
  "vrcforge_progress_create",
  "vrcforge_progress_update",
  "vrcforge_progress_delete",
]) {
  assert.ok(dashboard.includes(tool), `Agent TODO CRUD tool is missing: ${tool}`);
}

assert.match(zhCN, /"todo"\s*:/);
assert.match(zhCN, /"userAttachmentSources":\s*"用户附件来源"/);
assert.match(enUS, /"todo"\s*:\s*"Todo"/);
assert.match(enUS, /"userAttachmentSources":\s*"User attachment sources"/);
assert.match(zhCN, /"noUserAttachmentSources":/);
assert.match(enUS, /"noUserAttachmentSources":/);

console.log("agent TODO upper-right layout contract: ok");
