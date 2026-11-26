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
assert.match(app, /leftSidebarCollapsed/);
assert.match(app, /rightSidebarCollapsed/);
assert.equal([...app.matchAll(/rightSidebarAvailable=\{rightSidebarVisible\}\s+onToggleRightSidebar=\{toggleRightSidebar\}/g)].length, 2);
assert.match(titlebar, /disabled=\{!rightSidebarAvailable\}/);
assert.match(header, /disabled=\{!rightSidebarAvailable\}/);
assert.match(app, /SidebarHoverDrawer/);

console.log("panel toggle dedupe UI contract: ok");
