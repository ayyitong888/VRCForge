import assert from "node:assert/strict";
import { build } from "esbuild";
import { chromium } from "playwright";

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { initializeI18n } from "./src/i18n";
    import { useComposerDraft } from "./src/hooks/use-composer-draft";
    import { useSkillsWorkspaceController } from "./src/features/skills/use-skills-workspace-controller";
    import { VskOpenDialog } from "./src/components/skills/vsk-open-dialog";
    function Fixture() {
      const [view, setView] = useState("skills");
      const draft = useComposerDraft("chat-a", "", true);
      const skills = useSkillsWorkspaceController({
        endpoint: "local", runtimeConnected: true, bootstrapSkills: [],
        isSkillsActive: view === "skills", showSkills: () => setView("skills"),
        setError: message => { if (message) throw Error(message); },
      });
      return <>
        <button onClick={() => skills.openSkills()}>Skills</button>
        <button onClick={() => setView("chat")}>Chat</button>
        <output>{skills.skillNames.join()}</output>
        {view === "chat" && <textarea value={draft.input} onChange={event => draft.setInput(event.target.value)} />}
        <VskOpenDialog ready onPreflight={skills.preflightVskPackage}
          onImport={skills.importVskPackage} onManage={() => skills.openSkills()} />
      </>;
    }
    initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Fixture />));
  ` },
  jsx: "automatic", bundle: true, write: false,
});

const browser = await chromium.launch({channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge"});
try {
  const page = await browser.newPage({locale:"en-US"});
  page.setDefaultTimeout(4000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.setContent('<div id="root"></div>');
  await page.evaluate(() => {
    window.reads = [];
    window.packages = [];
    window.__TAURI_INTERNALS__ = {
      transformCallback: callback => callback,
      invoke: async (command, args) => {
        switch (command) {
          case "plugin:event|listen":
            if (args.event === "vrcforge:vsk-open") window.openPackage = args.handler;
            return 1;
          case "take_pending_vsk_paths": return window.pending || [];
          case "fetch_skills": return new Promise(resolve => reads.push(name => resolve({skills:[{name, source:"user"}], count:1})));
          case "check_skills": return {ok:true};
          case "fetch_skill_packages": return {installed:[]};
          case "preflight_skill_package":
            packages.push([command, args.request.body.packagePath]);
            return {ok:true, preview:{manifest:{name:"CancelFixture", version:"1"}}};
          default:
            packages.push([command]);
            throw Error(command);
        }
      },
    };
  });
  await page.addScriptTag({content:bundle.outputFiles[0].text});
  await page.waitForFunction(() => reads.length === 1 && window.openPackage !== undefined);
  await page.getByRole("button", {name:"Skills"}).click();
  await page.evaluate(() => reads[1]("manual"));
  await page.getByText("manual", {exact:true}).waitFor();
  await page.evaluate(() => reads[0]("obsolete"));
  await page.getByRole("button", {name:"Chat"}).click();
  const draft = page.locator("textarea");
  await draft.fill("Keep this draft");
  const path = "D:/Synthetic/fixture.vsk";
  await page.evaluate(path => { window.pending = [path]; window.openPackage({}); }, path);
  await page.getByText("CancelFixture", {exact:true}).waitFor();
  await page.locator("[data-vsk-cancel]").click();
  await page.getByRole("dialog").waitFor({state:"detached"});
  assert.deepEqual(await page.evaluate(() => window.packages), [["preflight_skill_package", path]]);
  assert.equal(await draft.inputValue(), "Keep this draft");
  assert.equal(await page.locator("output").innerText(), "manual");
  assert.deepEqual(errors, []);
  console.log("PASS: manual registry survives late poll, chat package cancel preserves draft without import");
} finally {
  await browser.close();
}
