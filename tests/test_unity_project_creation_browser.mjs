import assert from "node:assert/strict";
import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { build } from "esbuild";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const projectPath = "D:/fixture/Avatar demo";
const theme = await readFile("src/theme.css", "utf8");
const styles = (await readFile("src/styles.css", "utf8")).replace(/^@import .*;\r?$/gm, "");
const { css } = await postcss([tailwindcss]).process(`${theme}\n${styles}`, { from: "src/styles.css" });
const fixture = await build({
  stdin: {
    resolveDir: process.cwd(),
    loader: "tsx",
    contents: `
      import { useState } from "react";
      import { createRoot } from "react-dom/client";
      import i18n from "i18next";
      import { initReactI18next } from "react-i18next";
      import en from "./src/locales/en-US.json";
      import zh from "./src/locales/zh-CN.json";
      import { ProjectPickerModal } from "./src/components/project/project-picker-modal";
      import { createUnityProject } from "./src/lib/api/project";

      await i18n.use(initReactI18next).init({ lng: "en-US", interpolation: { escapeValue: false }, resources: { "en-US": { translation: en }, "zh-CN": { translation: zh } } });
      window.changeLanguage = (lng) => i18n.changeLanguage(lng);
      window.projectParentPath = "D:/fixture/projects";
      const listeners = new Map();
      const callbacks = new Map();
      let nextId = 0;
      window.packageEvent = (data) => {
        for (const [id, event] of listeners) {
          if (event === "vrcforge-backend-event") callbacks.get(id)?.({ event, id, payload: { type: "packageProgress", payload: data } });
        }
      };
      window.__TAURI_EVENT_PLUGIN_INTERNALS__ = {
        unregisterListener(_event, id) { listeners.delete(id); callbacks.delete(id); },
      };
      window.__TAURI_INTERNALS__ = {
        transformCallback(fn) { callbacks.set(++nextId, fn); return nextId; },
        async invoke(command, args) {
          if (command === "plugin:event|listen") {
            if (window.rejectListen) throw new Error("Fixture event bridge disconnected");
            listeners.set(args.handler, args.event);
            return args.handler;
          }
          if (command === "plugin:event|unlisten") return;
          if (command === "select_folder") return window.projectParentPath;
          if (command === "register_unity_project_managers") {
            window.retryPath = args.request.projectPath;
            return { ok: true, projectPath: window.retryPath, catalogs: [
              { catalog: "unityHub", status: "already_registered" }, { catalog: "vcc", status: "registered" },
            ] };
          }
          if (command === "create_unity_project") {
            return new Promise((resolve, reject) => { window.creationResponse = { requestId: args.request.requestId, resolve, reject }; });
          }
          throw new Error(command);
        },
      };
      const noop = () => {};
      function Fixture() {
        const [open, setOpen] = useState(false);
        const [selected, setSelected] = useState("");
        const [projectType, setProjectType] = useState("unity");
        return <>
          <button type="button" onClick={() => setOpen(true)}>Open project picker</button>
          <button type="button" data-background>Background action</button>
          <output aria-label="Selected project">{selected}</output>
          <ProjectPickerModal
            open={open} projects={[]} hiddenProjects={[]} customPathSet={new Set()} saving={false}
            newProjectPath="" error="" projectType={projectType} onProjectTypeChange={setProjectType} onClose={() => setOpen(false)}
            onSelectProject={noop} onRemoveCustomProject={noop} onRestoreProject={noop}
            onNewProjectPathChange={noop} onClearError={noop} onAddProjectPath={noop} onBrowseProjectFolder={noop}
            creation={{
              options: { templates: [{name:"Avatar", path:"D:/fixture/template", unityVersion:"2022.3.22f1", source:"local"}], loading:false, error:"" },
              loadOptions: noop,
              create: createUnityProject,
              select: setSelected,
            }}
          />
        </>;
      }
      createRoot(document.getElementById("root")).render(<Fixture />);
    `,
  },
  bundle: true, write: false, format: "esm", jsx: "automatic",
});

const server = createServer((request, response) => {
  if (request.url === "/fixture.js") {
    response.setHeader("Content-Type", "text/javascript");
    response.end(fixture.outputFiles[0].text);
  } else {
    response.setHeader("Content-Type", "text/html");
    response.end('<div id="root"></div><script type="module" src="/fixture.js"></script>');
  }
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage();
  page.on("pageerror", (error) => console.error(error));
  page.setDefaultTimeout(5000);
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.addStyleTag({ content: css });
  const focusRingSpace = (field) => field.evaluate((element) => {
    let scrollport = element.parentElement;
    while (scrollport && getComputedStyle(scrollport).overflowY !== "auto") scrollport = scrollport.parentElement;
    const viewport = scrollport.getBoundingClientRect();
    const bounds = element.getBoundingClientRect();
    return {
      left: bounds.left - viewport.left - scrollport.clientLeft,
      right: viewport.left + scrollport.clientLeft + scrollport.clientWidth - bounds.right,
    };
  });
  const launcher = page.getByRole("button", { name: "Open project picker" });
  await launcher.click();
  const picker = page.getByRole("dialog");
  assert.equal(await page.locator("dialog:modal").count(), 1, "project picker makes the background inert");
  await page.locator("[data-background]").evaluate(el => el.focus());
  assert.ok(await picker.evaluate(el => el.contains(document.activeElement)), "background cannot take focus");
  await page.keyboard.press("Escape");
  await picker.waitFor({ state: "hidden" });
  assert.ok(await launcher.evaluate(el => el === document.activeElement), "picker restores its opener");

  await launcher.click();
  const general = picker.getByRole("radio", { name: "General project" });
  const unity = picker.getByRole("radio", { name: "Unity project" });
  const hasRing = (radio) => radio.evaluate((element) => getComputedStyle(element).boxShadow !== "none");
  assert.equal(await hasRing(general), false, "unchecked project type has no pointer highlight at rest");
  await picker.getByText("General project", { exact: true }).hover();
  assert.equal(await general.isChecked(), false, "hover does not select the project type");
  assert.equal(await hasRing(general), true, "hover over the label highlights the unchecked radio");
  const pickerRingSpace = await focusRingSpace(general);
  await picker.getByText("General project", { exact: true }).click();
  assert.equal(await general.isChecked(), true, "click selects the project type");
  assert.equal(await hasRing(general), false, "mouse selection shows the native selected style without the hover ring");
  await page.keyboard.press("ArrowRight");
  assert.equal(await unity.isChecked(), true, "keyboard navigation still selects the next option");
  assert.equal(await hasRing(unity), true, "the keyboard retains a visible focus indicator");
  const createUnity = page.getByRole("button", { name: "Create Unity Project" });
  await createUnity.click();
  assert.equal(await page.locator("dialog:modal").count(), 2, "Unity creation is the top modal");
  await page.keyboard.press("Escape");
  assert.equal(await page.locator("dialog:modal").count(), 1, "Escape returns to picker from creation");
  assert.ok(await createUnity.evaluate(el => el === document.activeElement), "picker focuses the nested launcher again");
  await createUnity.click();
  const name = page.getByRole("textbox", { name: "Project name" });
  assert.ok(await name.evaluate(el => el === document.activeElement), "project name starts focused");
  const nameRingSpace = await focusRingSpace(name);
  // The shared controls draw a 2px ring with a 1px offset beyond the border.
  assert.ok(nameRingSpace.left >= 3 && nameRingSpace.right >= 3, `project name ring is clipped: ${JSON.stringify(nameRingSpace)}`);
  assert.ok(pickerRingSpace.left >= 3, `project type ring is clipped: ${JSON.stringify(pickerRingSpace)}`);
  await name.fill("Avatar demo");
  await page.getByRole("button", { name: "Choose Folder" }).click();
  const create = page.getByRole("button", { name: "Create Project", exact: true });
  await create.click();
  await page.waitForFunction(() => window.creationResponse);
  const firstId = await page.evaluate(() => window.creationResponse.requestId);
  assert.ok(firstId);
  const emit = (requestId, phase, extras = {}) => page.evaluate((data) => window.packageEvent(data),
    { scope: "create", requestId, phase, packages: ["com.example.avatar@1.0"], ...extras });
  await emit(firstId, "downloading");
  const bar = page.getByRole("progressbar");
  await page.getByRole("progressbar", { name: "Downloading dependencies" }).waitFor();
  const activityAnimation = () => bar.evaluate(el => getComputedStyle(el.nextElementSibling).animationName);
  assert.equal(await bar.getAttribute("value"), null, "unknown totals stay indeterminate");
  assert.notEqual(await activityAnimation(), "none");
  await page.evaluate(() => window.creationResponse.reject({
    errorType: "backendJsonError", status: 409, code: "project_path_exists", detail: "[redacted]",
  }));
  const conflict = page.getByRole("alert");
  await conflict.getByText(/This folder already exists.*go back and select it.*choose a different folder or name/).waitFor();
  await bar.waitFor({ state: "hidden" });
  await emit(firstId, "done");
  assert.equal(await bar.count(), 0);
  assert.equal(await page.getByLabel("Selected project").textContent(), "", "a conflict cannot select the occupied path");

  await page.evaluate(() => { window.projectParentPath = null; });
  await page.getByRole("button", { name: /Choose Folder/ }).click();
  await conflict.waitFor({ state: "visible" });
  await page.evaluate(() => { window.projectParentPath = "D:/fixture"; });
  await page.getByRole("button", { name: /Choose Folder/ }).click();
  await conflict.waitFor({ state: "hidden" });

  await create.click();
  await page.getByRole("button", { name: "Creating project…" }).waitFor();
  const currentId = await page.evaluate(() => window.creationResponse.requestId);
  assert.notEqual(currentId, firstId);
  await emit(firstId, "downloading");
  await emit(currentId, "downloading", { scope: "agent" });
  assert.equal(await bar.count(), 0, "previous attempts and agent operations cannot claim the dialog");
  await emit(currentId, "downloading", { completed: 0, total: 3, downloadedBytes: 8192 });
  await page.getByRole("progressbar", { name: "Downloading dependencies" }).waitFor();
  assert.equal(await bar.getAttribute("max"), "3");
  assert.equal(await bar.getAttribute("value"), null);
  assert.notEqual(await activityAnimation(), "none");
  await page.getByText("0 / 3 packages").waitFor();
  await page.getByText("8.2 kB downloaded").waitFor();
  await emit(currentId, "downloading", { completed: 0, total: 3, downloadedBytes: 15346594 });
  await page.getByText("15.3 MB downloaded").waitFor();
  assert.equal(await bar.getAttribute("value"), null, "bytes cannot advance the package count");
  await page.getByText("com.example.avatar@1.0", { exact: true }).waitFor();
  if (process.env.VRCFORGE_PROGRESS_SCREENSHOT) {
    await page.evaluate(() => window.changeLanguage("zh-CN"));
    await page.getByRole("progressbar", { name: "\u6b63\u5728\u4e0b\u8f7d\u4f9d\u8d56" }).waitFor();
    await page.screenshot({ path: process.env.VRCFORGE_PROGRESS_SCREENSHOT });
    await page.evaluate(() => window.changeLanguage("en-US"));
  }
  await emit(currentId, "downloading", { completed: 1, total: 3, downloadedBytes: 90 });
  await page.getByText("90 bytes downloaded").waitFor();
  await page.getByText("1 / 3 packages").waitFor();
  assert.equal(await bar.getAttribute("value"), "1");
  assert.equal(await bar.evaluate(el => el.nextElementSibling === null), true);
  await emit(currentId, "cached", { packages: ["com.example.shader"], completed: 2, total: 3 });
  await page.getByRole("progressbar", { name: "Using cached dependencies" }).waitFor();
  await page.getByText("com.example.shader", { exact: true }).waitFor();
  assert.equal(await page.getByText(/downloaded$/).count(), 0);
  await emit(currentId, "done", { packages: [], completed: 3, total: 3 });
  await page.getByRole("progressbar", { name: "Dependencies ready" }).waitFor();
  await page.keyboard.press("Escape");
  assert.equal(await page.locator("dialog:modal").count(), 2, "busy creation cannot be dismissed");
  await page.evaluate((path) => window.creationResponse.resolve({
    ok: true, projectPath: path, catalogs: [
      { catalog: "unityHub", status: "registered" },
      { catalog: "vcc", status: "failed", reason: "readback_failed" },
    ],
  }), projectPath);
  await page.getByText("Unity Hub · Registered").waitFor({ timeout: 2500 });
  assert.ok(await page.getByText(/VCC.*Registration unconfirmed/).isVisible());
  assert.equal(await create.count(), 0);
  await page.getByRole("button", { name: "Retry registration" }).click();
  assert.equal(await page.evaluate(() => window.retryPath), projectPath);
  await page.getByRole("dialog").waitFor({ state: "hidden" });
  await emit(currentId, "failed");
  assert.equal(await bar.count(), 0);
  assert.equal(await page.getByLabel("Selected project").textContent(), projectPath);
  assert.ok(await launcher.evaluate(el => el === document.activeElement), "creation restores the original picker opener");
  await page.evaluate(() => { window.rejectListen = true; window.creationResponse = null; });
  await launcher.click();
  await createUnity.click();
  await page.getByRole("textbox", { name: "Project name" }).fill("Offline progress");
  await page.getByRole("button", { name: "Choose Folder" }).click();
  await create.click();
  await page.waitForFunction(() => window.creationResponse);
  await page.evaluate(() => window.creationResponse.resolve({ ok: true, projectPath: "D:/fixture/Offline progress" }));
  await page.getByRole("dialog").waitFor({ state: "hidden" });
  assert.equal(await page.getByLabel("Selected project").textContent(), "D:/fixture/Offline progress");
} finally {
  await browser.close();
  server.close();
}
