import assert from "node:assert/strict";
import test from "node:test";
import { createRequire } from "node:module";
import { readFile } from "node:fs/promises";
import { build } from "esbuild";
import postcss from "postcss";
import tailwind from "tailwindcss";

const css = (await postcss([tailwind("tailwind.config.ts")]).process(
  "@tailwind base; @tailwind utilities;\n" + await readFile("src/theme.css", "utf8"),
  { from: undefined },
)).css;
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React, { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { AppTooltipLayer } from "./src/components/ui/app-tooltip";
    import { Composer } from "./src/components/chat/composer";
    import { initializeI18n, setLocale } from "./src/i18n";
    window.setPermissionFixtureLocale = setLocale;
    window.submissions = 0;
    function Fixture() {
      const [input, setInput] = useState("");
      const [layout, setLayout] = useState({ questionPromptVisible: true, mainProvider: "chatgpt", model: "gpt-6.1-sol" });
      window.setComposerLayout = (patch) => setLayout(current => ({ ...current, ...patch }));
      return <Composer input={input} setInput={setInput} sending={false} {...layout}
        onSubmit={event => { event?.preventDefault(); window.submissions += 1; }} onSwitchMode={() => {}} onOpenModelSettings={() => {window.modelOpened = true}} />;
    }
    void initializeI18n().then(() => createRoot(document.getElementById("root")).render(<><AppTooltipLayer /><Fixture /></>));
  ` },
  bundle: true, write: false, platform: "browser", format: "iife", jsx: "automatic",
});

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const browser = await chromium.launch({ headless: true, channel: "msedge" });
try {
  const page = await browser.newPage({ locale: "en-US", viewport: { width: 800, height: 600 } });
  await page.setContent('<main id="root"></main>');
  await page.addStyleTag({ content: css });
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  const input = page.locator("textarea");
  await input.waitFor();
  const geometry = () => input.evaluate((element) => {
    const centerY = (node) => {
      const rect = node.getBoundingClientRect();
      return rect.top + rect.height / 2;
    };
    const style = getComputedStyle(element);
    const lineHeight = parseFloat(style.lineHeight);
    const lines = element.value.split("\n").length;
    const textCenter = element.getBoundingClientRect().top + parseFloat(style.paddingTop) + lines * lineHeight / 2;
    const form = element.closest("form");
    return {
      textCenter, lineHeight, height: element.offsetHeight,
      plusCenter: centerY(form.querySelector("[data-composer-action-menu] svg")),
      modelCenter: centerY(form.querySelector('button[aria-label^="Change model, currently "]')),
    };
  });
  const assertCentered = async (label) => {
    const { textCenter, plusCenter, modelCenter, ...size } = await geometry();
    assert.ok(Math.abs(textCenter - plusCenter) <= 1, `${label} is ${textCenter - plusCenter}px from the add icon center`);
    assert.ok(Math.abs(textCenter - modelCenter) <= 1, `${label} is ${textCenter - modelCenter}px from the model label center`);
    return size;
  };
  const oneLine = await assertCentered("placeholder");
  await input.fill("Short message");
  assert.equal((await assertCentered("single-line draft")).height, oneLine.height);
  await input.fill("First line\nSecond line");
  const twoLines = await assertCentered("two-line draft");
  assert.equal(twoLines.height, oneLine.height + twoLines.lineHeight, "the textarea still grows by one line");
  await input.fill("");
  await page.evaluate(() => window.setComposerLayout({ questionPromptVisible: false }));
  const regularHeight = () => input.evaluate((element) => element.offsetHeight);
  await page.waitForFunction(() => !document.querySelector("textarea").className.includes("row-start-1"));
  assert.equal(await regularHeight(), oneLine.height, "an empty ordinary composer uses one line");
  await input.fill("First line\nSecond line");
  assert.equal(await regularHeight(), twoLines.height, "ordinary drafts grow with their contents");
  await input.fill(Array.from({ length: 30 }, () => "Long draft").join("\n"));
  assert.equal(await regularHeight(), 128, "ordinary composer stops growing and scrolls");
  await input.fill("");
  assert.equal(await regularHeight(), oneLine.height, "clearing a draft restores the compact height");
  console.log("question and ordinary composers fit their drafts and keep compact empty states");
  console.log("compact question composer centers placeholder and drafts with its controls");

  await page.setViewportSize({ width: 1360, height: 900 });
  await test("long model label cannot cover Send in a narrow desktop content pane", async () => {
    const model = "team/example-model-with-long-provider-qualified-identifier-20261116";
    await page.evaluate(model => {
      document.getElementById("root").style.cssText = "width:370px;margin:440px 0 0 440px";
      window.setComposerLayout({ questionPromptVisible: false, mainProvider: "custom", model });
    }, model);
    const modelButton = page.getByRole("button", { name: `Change model, currently ${model}`, exact: true });
    assert.equal(await modelButton.innerText({ timeout: 3000 }), model);
    await modelButton.hover();
    const tooltip = page.locator("[data-app-tooltip-layer]");
    await tooltip.waitFor({ state: "visible", timeout: 3000 });
    assert.equal(await tooltip.innerText(), model);
    await modelButton.click();
    assert.equal(await page.evaluate(() => window.modelOpened), true);
    await input.fill("send from narrow pane");
    const send = page.locator("[data-composer-send]");
    const geometry = await send.evaluate(button => {
      const rect = button.getBoundingClientRect();
      const hit = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
      const form = button.closest("form");
      return { reachable: button === hit || button.contains(hit), overflow: form.scrollWidth - form.clientWidth };
    });
    assert.ok(geometry.reachable, `Send is covered; composer overflow=${geometry.overflow}px`);
    assert.ok(geometry.overflow <= 1, `model label overflows by ${geometry.overflow}px`);
    await send.click();
    assert.equal(await page.evaluate(() => window.submissions), 1);
  });

  await test("pending-question permission menu opens toward the available content", async () => {
    await page.evaluate(() => {
      document.getElementById("root").style.cssText = "width:360px;margin:440px 0 0 440px";
      window.setComposerLayout({ questionPromptVisible: true, mainProvider: "chatgpt", model: "gpt-6.1-sol" });
    });
    await page.getByRole("button", { name: "Change model, currently gpt-6.1-sol", exact: true }).waitFor();
    const permission = page.locator("button:has(svg.lucide-shield)");
    await permission.click();
    const menu = permission.locator("..").locator("div.absolute");
    const menuRect = await menu.boundingBox();
    const formRect = await page.locator("form").boundingBox();
    assert.ok(menuRect.x >= formRect.x - 1, "permission menu must remain inside the content's left edge");
    assert.ok(menuRect.x + menuRect.width <= formRect.x + formRect.width + 1,
      `permission menu overflows content by ${menuRect.x + menuRect.width - formRect.x - formRect.width}px`);
    assert.ok(menuRect.y >= 0 && menuRect.y + menuRect.height <= page.viewportSize().height,
      "permission menu must remain visible vertically");
    assert.equal(await menu.locator("button").count(), 3);
    const fullDescription = "AI can run actions directly without asking you to confirm each one.";
    assert.equal(await menu.getByText("Full Permission", { exact: true }).count(), 1);
    assert.equal(await menu.getByText(fullDescription, { exact: true }).isVisible(), true);

    await page.evaluate(() => window.setPermissionFixtureLocale("zh-CN"));
    await menu.getByText("AI 可直接执行操作，不再逐项确认。", { exact: true }).waitFor();
    assert.equal(await menu.getByText("完全权限", { exact: true }).count(), 1);
    assert.equal(await menu.getByText("普通操作自动审核，高风险或信息不足时手动确认。", { exact: true }).isVisible(), true);
  });
} finally {
  await browser.close();
}
