import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { build } from "esbuild";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { Composer } from "./src/components/chat/composer";
    import { SettingsSearchNavigation } from "./src/components/settings/settings-search-navigation";
    import { initializeI18n } from "./src/i18n";

    function Fixture() {
      const [input, setInput] = useState("");
      const [questionPromptVisible, setQuestionPromptVisible] = useState(false);
      return <>
        <button type="button" onClick={() => setQuestionPromptVisible(true)}>Show question</button>
        <Composer input={input} setInput={setInput} questionPromptVisible={questionPromptVisible}
          providerLabel="ChatGPT" model="Fixture model" sending={false} onSubmit={() => {}} onSwitchMode={() => {}} />
        <SettingsSearchNavigation developerOptionsEnabled={false} onSelect={() => {}} />
      </>;
    }
    void initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Fixture />));
  ` },
  bundle: true, write: false, format: "iife", jsx: "automatic",
});
const theme = await readFile("src/theme.css", "utf8");
const styles = await readFile("src/styles.css", "utf8");
const css = await postcss([tailwindcss]).process(
  `${theme}\n${styles.replace(/^@import .*;\r?\n/gm, "")}`, { from: "src/styles.css" },
);
const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage();
  await page.setContent('<html data-vrcforge-palette="sunset"><main id="root"></main></html>');
  await page.addStyleTag({ content: css.css });
  await page.addScriptTag({ content: bundle.outputFiles[0].text });

  const assertBorderlessFocus = async (input, label) => {
    await input.click();
    const focus = await input.evaluate(element => {
      const { boxShadow, outlineStyle } = getComputedStyle(element);
      return { focused: element === document.activeElement, boxShadow, outlineStyle };
    });
    assert.deepEqual(focus, { focused: true, boxShadow: "none", outlineStyle: "none" }, label);
  };

  const composer = page.locator("form textarea");
  await assertBorderlessFocus(composer, "Composer pointer focus");
  await page.getByRole("button", { name: "Show question" }).click();
  await assertBorderlessFocus(composer, "Composer pointer focus with a question open");
  const search = page.getByRole("search");
  await assertBorderlessFocus(search.getByRole("searchbox"), "Settings search pointer focus");
  assert.notEqual(await search.evaluate(element => getComputedStyle(element).boxShadow), "none");
  console.log("PASS Composer and settings search have no inner focus ring");
} finally {
  await browser.close();
}
