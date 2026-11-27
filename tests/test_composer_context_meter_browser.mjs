import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { build } from "esbuild";

const fixture = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { Composer } from "./src/components/chat/composer";
    import { AppTooltipLayer } from "./src/components/ui/app-tooltip";
    import { buildContextUsageFromRuntime } from "./src/lib/conversation-utils";
    import i18n, { initializeI18n, setLocale } from "./src/i18n";

    const sample = { exact: true, peakInputTokens: 59628, model: "fixture-model", provider: "fixture" };
    function Fixture() {
      const [mode, setMode] = useState("empty");
      const [question, setQuestion] = useState(false);
      const [input, setInput] = useState("");
      const usage = mode === "empty" ? undefined : buildContextUsageFromRuntime(
        mode === "capacity only" ? undefined : sample,
        "fixture", mode === "new model" ? "another-fixture-model" : "fixture-model", undefined,
        i18n.t.bind(i18n), mode === "unknown capacity" ? undefined : 272000,
      );
      return <>
        {["capacity only", "measured", "unknown capacity", "new model"].map(next =>
          <button key={next} type="button" onClick={() => setMode(next)}>{next}</button>
        )}
        <button type="button" onClick={() => setQuestion(true)}>question mode</button>
        <Composer input={input} setInput={setInput} sending={false} questionPromptVisible={question}
          contextUsage={usage} onSubmit={() => {}} onSwitchMode={() => {}} />
        <AppTooltipLayer />
      </>;
    }
    void initializeI18n().then(() => setLocale("en-US")).then(() => createRoot(document.getElementById("root")).render(<Fixture />));
  ` },
  bundle: true, write: false, format: "iife", jsx: "automatic",
});

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  await page.setContent('<main id="root"></main>');
  await page.addScriptTag({ content: fixture.outputFiles[0].text });
  await page.locator("form textarea").waitFor();
  const meter = page.locator("[data-context-meter]");
  const displayed = (value) => meter.getByText(value, { exact: true });
  const click = (name) => page.getByRole("button", { name, exact: true }).click();

  assert.equal(await meter.isVisible(), true, "a new conversation always displays the context ring");
  assert.equal(await meter.getAttribute("data-context-percent"), "unknown");
  assert.equal(await displayed("0%").count(), 0);

  await click("capacity only");
  assert.equal(await meter.isVisible(), true);
  assert.equal(await displayed("0%").count(), 0, "known capacity alone is not usage");

  await click("measured");
  assert.equal(await displayed("22%").isVisible(), true);
  assert.match(await meter.getAttribute("aria-label"), /Used 59,628, total 272,000/);

  await click("question mode");
  assert.equal(await displayed("22%").isVisible(), true, "question mode shows the same usage");

  await click("unknown capacity");
  assert.equal(await meter.getAttribute("data-context-percent"), "unknown");
  assert.equal(await displayed("59,628").isVisible(), true, "known usage is shown even without a percentage");

  await click("new model");
  assert.equal(await meter.isVisible(), true);
  assert.equal(await displayed("59,628").count(), 0, "usage from another model is not reused");
  assert.equal(await displayed("22%").count(), 0);
  console.log("PASS Composer keeps the ring visible and displays only reported usage values");
} finally {
  await browser.close();
}
