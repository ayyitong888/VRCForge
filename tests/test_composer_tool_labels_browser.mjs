import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { build } from "esbuild";
import { chromium } from "playwright";
import postcss from "postcss";
import tailwind from "tailwindcss";

const fixture = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { useState } from "react";
    import { flushSync } from "react-dom";
    import { createRoot } from "react-dom/client";
    import { Composer } from "./src/components/chat/composer";
    import { ConversationCard } from "./src/components/chat/conversation-card";
    import { useComposerDraft } from "./src/hooks/use-composer-draft";
    import { useThemeCustomization } from "./src/hooks/use-theme-customization";
    import { initializeI18n, setLocale } from "./src/i18n";

    const savedItems = JSON.parse(JSON.stringify([
      { id: "desktop", type: "user", computerUse: true, text: "**打开记事本**" },
      { id: "unity", type: "user", text: "如有需要，请使用当前 Unity 窗口。\\n\\n**查看模型**" },
      { id: "plain", type: "user", text: "**普通消息**" },
      { id: "long", type: "user", computerUse: true, text: "内容".repeat(340) },
    ]));
    function Fixture() {
      const { updateThemeCustomization } = useThemeCustomization();
      window.applyTheme = (theme, palette) => {
        const root = document.documentElement;
        root.classList.toggle("dark", theme === "dark");
        root.dataset.theme = theme;
        flushSync(() => updateThemeCustomization({ palette, accentColor: "#14b8a6" }));
      };
      const { input, setInput, unityCaptureRequested, reserveUnityCapture, removeUnityCapture, beginSubmission } =
        useComposerDraft("fixture", "", true);
      const [planMode, setPlanMode] = useState(false);
      const [items, setItems] = useState(savedItems);
      return (
        <div className="mx-auto max-w-lg space-y-3 p-6">
          {items.map(item => <div key={item.id} id={item.id}><ConversationCard item={item} /></div>)}
          <Composer input={input} setInput={setInput} sending={false}
            actions={[{ id: "desktop", label: "Computer Use", description: "" },
              { id: "screenshot", label: "Capture Unity view", description: "" }]}
            onAction={id => {
              if (id === "desktop") setInput(text => "/desktop " + text);
              if (id === "screenshot") window.finishCapture = reserveUnityCapture();
            }}
            planMode={planMode} onPlanModeChange={setPlanMode}
            onRemoveUnityCapture={unityCaptureRequested ? removeUnityCapture : undefined}
            onSubmit={event => {
              event?.preventDefault();
              const computerUse = input.startsWith("/desktop ");
              const text = computerUse ? input.slice("/desktop ".length) : input;
              setItems(old => [...old, { id: "sent-" + old.length, type: "user", text, computerUse, unityCaptureRequested, planMode }]);
              beginSubmission()(true);
            }}
            onSwitchMode={() => {}} />
        </div>
      );
    }
    void initializeI18n().then(() => setLocale("zh-CN")).then(() => createRoot(document.getElementById("root")).render(<Fixture />));
  ` },
  bundle: true, write: false, format: "iife", jsx: "automatic",
});

const themeCss = await readFile(new URL("../src/theme.css", import.meta.url), "utf8");
const css = await postcss([tailwind("tailwind.config.ts")]).process(
  `@tailwind base; @tailwind components; @tailwind utilities;\n${themeCss}`, { from: undefined },
);
const browser = await chromium.launch({ channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage();
  await page.setContent('<div id="root"></div>');
  await page.addStyleTag({ content: css.css });
  await page.addScriptTag({ content: fixture.outputFiles[0].text });

  const input = page.locator("textarea");
  const pick = async id => {
    await page.locator("[data-composer-action-menu]").click();
    await page.locator(`[data-composer-action="${id}"]`).click();
  };
  await input.fill("查当前场景");
  await pick("desktop");
  const draft = page.locator("[data-composer-computer-use]");
  await draft.waitFor({ timeout: 5_000 });
  const assertPaletteColors = async selectors => {
    for (const theme of ["light", "dark"]) {
      for (const palette of ["default", "ocean", "violet", "sakura", "forest", "sunset", "custom"]) {
        const { expected, actual } = await page.evaluate(({ theme, palette, selectors }) => {
          window.applyTheme(theme, palette);
          const probe = document.createElement("span");
          probe.style.color = "hsl(var(--primary))";
          document.body.append(probe);
          const expected = getComputedStyle(probe).color;
          probe.remove();
          const actual = selectors.map(selector => Array.from(document.querySelectorAll(selector), el => getComputedStyle(el).color));
          return { expected, actual };
        }, { theme, palette, selectors });
        for (const [index, colors] of actual.entries()) {
          assert.ok(colors.length, `${selectors[index]} renders`);
          assert.ok(colors.every(color => color === expected), `${theme}/${palette}: ${selectors[index]} uses ${expected}, got ${colors}`);
        }
      }
    }
    await page.evaluate(() => window.applyTheme("light", "default"));
  };
  const labels = page.locator('[data-message-tool="desktop"]');
  assert.equal(await labels.count(), 3);
  for (const id of ["desktop", "unity", "long"]) {
    const sent = page.locator(`#${id} [data-message-tool="desktop"]`);
    assert.equal(await sent.innerText(), await draft.innerText());
    assert.equal(await sent.locator("svg").count(), 1);
  }
  assert.equal(await page.locator("#desktop strong").innerText(), "打开记事本");
  assert.equal(await page.locator("#unity strong").innerText(), "查看模型");
  assert.doesNotMatch(await page.locator("#unity").innerText(), /Unity 窗口/);
  await page.locator("#long summary").click();
  assert.equal(await page.locator('#long [data-message-tool="desktop"]').isVisible(), true);
  await pick("plan");
  await pick("screenshot");
  const capture = page.locator("[data-composer-unity-capture]");
  assert.equal(await capture.count(), 0);
  await page.evaluate(() => window.finishCapture(false));
  assert.equal(await capture.count(), 0);
  await pick("screenshot");
  await page.evaluate(() => window.finishCapture(true));
  await capture.waitFor();
  const plan = page.locator("[data-composer-plan-mode]");
  const beforeSend = [await draft.innerText(), await capture.innerText(), await plan.innerText()];
  await assertPaletteColors(["[data-composer-computer-use]", "[data-composer-unity-capture]", "[data-composer-plan-mode]", "[data-message-tool]"]);
  assert.equal(await input.inputValue(), "查当前场景");
  const send = page.locator("[data-composer-send]");
  await send.click();
  const sent = page.locator("#sent-4");
  assert.deepEqual(await sent.locator("[data-message-tool]").allTextContents(), beforeSend);
  await assertPaletteColors(["#sent-4 [data-message-tool]"]);
  assert.equal(await capture.count(), 0);
  assert.equal(await draft.count(), 0);
  await plan.click();
  assert.equal(await plan.count(), 0);
  await input.fill("下一条消息");
  await pick("screenshot");
  await send.click();
  await page.evaluate(() => window.finishCapture(true));
  assert.equal(await capture.count(), 0, "late screenshot receipt stays out of a different draft");
  assert.equal(await page.locator("#sent-5 [data-message-tool]").count(), 0);
  console.log("Computer Use, Plan and Unity capture retain themed labels across seven light and dark palettes");
} finally {
  await browser.close();
}
