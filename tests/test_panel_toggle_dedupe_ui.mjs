import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { resolve } from "node:path";

const root = resolve(import.meta.dirname, "..");
const [app, sidebar, titlebar, header, rightRail] = await Promise.all([
  readFile(resolve(root, "src", "App.tsx"), "utf8"),
  readFile(resolve(root, "src", "components", "sidebar", "app-sidebar.tsx"), "utf8"),
  readFile(resolve(root, "src", "components", "workspace", "desktop-titlebar.tsx"), "utf8"),
  readFile(resolve(root, "src", "components", "workspace", "workspace-header.tsx"), "utf8"),
  readFile(resolve(root, "src", "components", "runtime", "runtime-sidebar.tsx"), "utf8"),
]);

assert.doesNotMatch(sidebar, /PanelLeftClose|PanelLeftOpen|onToggleSidebar/);
assert.doesNotMatch(rightRail, /PanelRightClose|PanelRightOpen/);
assert.doesNotMatch(app, /data-vrcforge-right-sidebar-restore/);
assert.match(titlebar, /data-vrcforge-left-sidebar-toggle/);
assert.match(titlebar, /data-vrcforge-right-sidebar-toggle/);
assert.match(header, /data-vrcforge-left-sidebar-toggle/);
assert.match(header, /data-vrcforge-right-sidebar-toggle/);
for (const component of ["DesktopTitlebar", "WorkspaceHeader"]) {
  const props = app.split("<" + component)[1].split("/>")[0];
  assert.match(props, /leftSidebarCollapsed=\{leftSidebarCollapsed\}\s+onToggleLeftSidebar=\{toggleLeftSidebar\}/);
  assert.match(props, /rightSidebarCollapsed=\{rightSidebarCollapsed\}\s+rightSidebarAvailable=\{rightSidebarVisible\}\s+onToggleRightSidebar=\{toggleRightSidebar\}/);
}
assert.match(titlebar, /disabled=\{!rightSidebarAvailable\}/);
assert.match(header, /disabled=\{!rightSidebarAvailable\}/);
assert.match(app, /SidebarHoverDrawer/);

console.log("panel toggle dedupe UI contract: ok");
